#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
汽水音乐 · 安卓版自动领听歌时长（Windows PC + ADB + OCR）
====================================================================
改写自 GitHub: wei6718189/qishuiAScriptProject（原版是 iOS + AScript 框架）。
安卓端没有 ascript.ios.* 这套 API，所以整体换成「ADB 截图 / 无障碍节点树 + 坐标点击」：

  * 识别：优先读 uiautomator 节点树里的文字（快、准、不吃图片资源）；
          节点树读不到时才用 OCR（RapidOCR）兜底，适配 Flutter/RN 这类自绘界面。
  * 点击：adb shell input tap
  * 无需 root、无需 LSPosed、不用装 APK。

业务流程与原版保持一致：
  1. 唤醒屏幕 → 启动汽水音乐
  2. 跳过开屏广告
  3. 你手动进入第一个激励广告（加 --auto-entry 让脚本自己找入口）
  4. 脚本接管：等倒计时结束 → 点「领取成功」→ 点「领取奖励」→ 自动进下一轮
  5. 连续 N 轮没领到 → 判定当日额度用完，自动退出

用法：
  python qishui_android.py --gui        图形界面（推荐）
  python qishui_android.py --diag       设备诊断
  python qishui_android.py --run        命令行直跑
  python qishui_android.py --selftest   无设备自检
"""

import argparse
import atexit
import io
import json
import os
import queue
import re
import subprocess
import sys
import time
import traceback
import xml.etree.ElementTree as ET

# ============================== 全局配置 ==============================
APP_LABEL = "汽水音乐"
# 安卓包名候选：不同渠道包名不一样，启动时自动探测，探测不到就用第一个
PKG_CANDIDATES = ["com.luna.music", "com.soda.music", "com.luna.music.lite"]

# 主循环
MAX_LOOP_COUNT = 50          # 最大轮数（防死循环）
LOOP_INTERVAL = 0.4          # 每轮轮询间隔（秒）；截图+OCR 约 0.4s，合计约 0.8s/轮
MAX_IDLE_ROUNDS = 10         # 连续多少轮没领到就退出

# —— 按屏幕比例划定的区域（左上角为 0,0，右下角为 1,1）——
REGION_SPLASH_SKIP = (0.72, 0.02, 1.00, 0.14)   # 开屏「跳过」按钮：右上角
REGION_CLAIM_TOP   = (0.52, 0.02, 1.00, 0.16)   # 倒计时结束后的「领取成功」：右上角
REGION_REWARD_BTN  = (0.10, 0.22, 0.90, 0.72)   # 弹窗「领取奖励」：只认中间，绝不下探到底部
REGION_CONTINUE    = (0.07, 0.25, 0.93, 0.68)   # 「继续观看」只认中间区（底部是下载诱导，绝不点）
REGION_LIVE_HINT   = (0.60, 0.03, 1.00, 0.20)   # 直播间右上角（更多直播 / 关闭）
REGION_ENTRY       = (0.42, 0.50, 1.00, 0.88)   # 播放页右下角「免费听1天」这类入口（实测 y≈70%）
REGION_DURATION_BTN = (0.70, 0.38, 1.00, 0.50)  # 任务中心页「领时长」绿色按钮（实测 y≈42%, x≈86%）
REGION_COIN_POPUP  = (0.15, 0.48, 0.90, 0.78)   # 签到/领金币弹窗里的绿色大按钮（实测 y≈55~60%）
REGION_AD_TOPRIGHT = (0.60, 0.01, 1.00, 0.12)   # 广告落地页右上角「继续观看 ×」/ 反馈
REGION_LIVE_CLOSE  = (0.88, 0.05, 1.00, 0.13)   # 直播间右上角关闭 ×（实测 x≈95%, y≈8.5%）
REGION_LIVE_ENTER  = (0.25, 0.60, 0.75, 0.72)   # 广告里「7s后进入直播间丨取消」提示（实测 y≈67%）
REGION_LIVE_RECO   = (0.05, 0.45, 0.95, 0.98)   # 退出直播间后的「为你精选直播」推荐弹窗
REGION_UNLOCK_BTN  = (0.20, 0.38, 0.80, 0.64)   # 挽留弹窗区域：文案 y≈40% + 红色「继续观看」按钮 y≈55%

# 关键词
KW_SPLASH   = ["跳过", "跳过广告", "关闭广告", "Skip"]
KW_CLAIM    = ["领取成功", "领取完成", "已领取"]
KW_REWARD   = ["领取奖励", "立即领取", "确认领取", "开心收下"]
KW_COUNTDOWN = ["秒后可领取", "秒后领取", "秒后关闭", "秒后获得", "s后可领取", "秒后可领奖励", "秒后可领"]
KW_CONTINUE = ["继续观看"]
KW_LIVE     = ["更多直播", "直播间", "直播中", "本场点赞", "人气榜", "关注"]
# 广告里即将进入直播间的提示，点「取消」可拦截
KW_LIVE_ENTER = ["进入直播间", "后进入直播", "取消"]
# 退出直播间后弹出的「为你精选以下直播」推荐页，必须点「退出不看了」才算彻底退出
KW_LIVE_RECO = ["为你精选以下直播", "退出不看了", "浏览更多直播"]
# 中途挽留弹窗「再看20秒继续解锁 第15日免费听」：要点「继续观看」才能继续解锁时长
KW_UNLOCK_HINT = ["继续解锁", "再看", "日免费听"]
# 奖励弹窗「再看1个视频提前得 第16日免费听」+ 红色「领取奖励」→ 点它才真正领时长
KW_REWARD_POPUP = ["提前得", "领取奖励"]
KW_CLOSE    = ["关闭", "关闭直播间", "×", "✕", "✖", "叉"]
KW_POPUP_CLOSE = ["关闭", "取消", "以后再说", "稍后", "暂不", "我知道了", "下次再说"]
KW_ENTRY    = ["免", "免费听", "立即解锁", "看视频领", "领时长", "免广告", "看广告"]
# 「领时长」按钮优先（任务中心页，进的是时长广告；区别于「领金币」进金币广告）
KW_DURATION = ["领时长", "领取时长", "免费听时长"]
# 签到/领金币弹窗：点它的绿色按钮才能进广告（实测「看广告膨胀领1188金币」）
KW_COIN_ENTRY = ["膨胀领", "看广告膨胀", "领金币", "领1188", "看广告领", "领更多金币"]
# 判定当前确实是金币/签到页面（避免误伤正常广告页）
KW_COIN_PAGE = ["明日签到", "连续签到", "签到提醒", "已连续签到", "金币收益"]

CONFIG_NAME = "config.json"
LOG_LIMIT = 4000

# 手机端临时文件统一放 /data/local/tmp：不写 /sdcard，不进相册/下载目录
TMP_DIR = "/data/local/tmp"
SHOT_REMOTE = TMP_DIR + "/_qishui_shot.png"
UI_REMOTE = TMP_DIR + "/_qishui_ui.xml"

# 运行期间保持亮屏，退出时恢复原设置（config.json 里可设 stay_on=false 关闭）
DEFAULT_STAY_ON = True
STAY_ON_ENABLED = DEFAULT_STAY_ON


# ============================== 基础工具 ==============================
class Logger:
    """日志：同时打到控制台和 GUI 回调"""

    def __init__(self, sink=None):
        self.sink = sink

    def __call__(self, msg):
        line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
        print(line, flush=True)
        if self.sink:
            try:
                self.sink(line)
            except Exception:
                pass


def in_region(cx, cy, rect, w, h):
    if not rect:
        return True
    x1, y1, x2, y2 = rect
    return (w * x1) <= cx <= (w * x2) and (h * y1) <= cy <= (h * y2)


def looks_like_regex(kw):
    return any(ch in kw for ch in "[]()|*+\\")


def kw_match(text, kw):
    if not text:
        return False
    if looks_like_regex(kw):
        try:
            return re.search(kw, text) is not None
        except re.error:
            return kw in text
    return kw.lower() in text.lower()


# ============================== 设备封装 ==============================
class Device:
    def __init__(self, log, adb="adb", serial=None):
        self.log = log
        self.adb = adb
        self.serial = serial
        self.pkg = None
        self.w = 0
        self.h = 0
        self._shot_cache = (0.0, None)
        self._shot_ttl = 0.35
        self._size_loaded = False
        self._orig_stayon = None    # 连接时记录，退出时恢复
        self.package = None         # config.json 指定的包名（可选）

    # ---------- 底层 ----------
    def _base(self):
        return [self.adb] + (["-s", self.serial] if self.serial else [])

    def shell(self, cmd, timeout=20, binary=False):
        try:
            p = subprocess.run(self._base() + ["shell", cmd], capture_output=True, timeout=timeout)
            out = p.stdout if binary else p.stdout.decode("utf-8", "replace")
            err = p.stderr.decode("utf-8", "replace")
            return out, err, p.returncode
        except FileNotFoundError:
            raise RuntimeError("找不到 adb，请把 platform-tools 里的 adb.exe 路径填进配置，或加进 PATH")
        except subprocess.TimeoutExpired:
            return (b"" if binary else ""), "timeout", 124

    def list_devices(self):
        p = subprocess.run([self.adb, "devices"], capture_output=True, timeout=15)
        lines = p.stdout.decode("utf-8", "replace").splitlines()
        return [l.split("\t")[0].strip() for l in lines[1:] if l.strip().endswith("device")]

    def connect(self):
        """校验连接；没有设备直接抛错"""
        devs = self.list_devices()
        if not devs:
            raise RuntimeError("没有检测到设备：请插 USB 数据线并开「USB 调试」，或用无线调试 adb connect ip:端口")
        if not self.serial:
            self.serial = devs[0]
        if self.serial not in devs:
            raise RuntimeError("指定的设备 %s 不在线，当前在线：%s" % (self.serial, ", ".join(devs)))
        self.log("已连接设备：" + self.serial)
        # 记下原始常亮设置，退出时还原，不给手机留持久改动
        if self._orig_stayon is None:
            out, _, _ = self.shell("settings get global stay_on_while_plugged_in")
            self._orig_stayon = (out.strip() or "0")
        # 意外退出（Ctrl+C / 崩溃）也保证清理手机临时文件、还原设置
        atexit.register(self.cleanup)

    def info(self):
        model, _, _ = self.shell("getprop ro.product.model")
        ver, _, _ = self.shell("getprop ro.build.version.release")
        return model.strip(), ver.strip()

    def screen_size(self, reload=False):
        # wm size 每次都要起一个子进程；分辨率一次运行里基本不变，缓存即可
        if self._size_loaded and not reload and self.w and self.h:
            return self.w, self.h
        out, _, _ = self.shell("wm size")
        m = re.search(r"Override size:\s*(\d+)x(\d+)", out) or re.search(r"Physical size:\s*(\d+)x(\d+)", out)
        if m:
            self.w, self.h = int(m.group(1)), int(m.group(2))
        else:
            self.w, self.h = 1080, 2400
        self._size_loaded = True
        return self.w, self.h

    def probe_tap(self):
        """探测点击权限：点 (1,1) 无感，点完立刻收起可能被拉下的通知栏"""
        out, err, code = self.shell("input tap 1 1")
        self.shell("cmd statusbar collapse")
        blocked = err and ("Injecting" in err or "SecurityException" in err or "permission" in err.lower())
        return (not blocked and code == 0), (err.strip().splitlines()[-1][:160] if blocked else "")

    def ensure_awake(self, log=None):
        """屏幕常亮 + 唤醒 + 解锁；锁屏就报可读错误"""
        if STAY_ON_ENABLED:
            self.shell("svc power stayon true")     # 插线时保持亮屏
        out, _, _ = self.shell("dumpsys window policy")
        if "mScreenOn = false" in out or "mScreenOn=false" in out:
            self.shell("input keyevent 224")    # 唤醒
            time.sleep(0.8)
            self.shell("wm dismiss-keyguard")
            self.shell("input swipe 600 2200 600 900 200")  # 上滑解锁
            time.sleep(1.0)
        self.shell("cmd statusbar collapse")    # 万一通知栏被拉下来了
        img = self.screencap(fresh=True)
        small = img.convert("L").resize((16, 16))
        # 用 tobytes() 而非已弃用的 getdata()，跨 Pillow 版本通用
        bright = sum(small.tobytes()) / 256.0
        if bright < 12:
            raise RuntimeError(
                "手机黑屏/锁屏，截不到画面。请先手动解锁手机并保持亮屏"
                "（建议在开发者选项里打开「不锁定屏幕」），再重新运行。"
            )
        return bright

    def tap(self, x, y):
        out, err, code = self.shell("input tap %d %d" % (int(x), int(y)))
        if err and ("Injecting" in err or "SecurityException" in err or "permission" in err.lower()):
            raise RuntimeError(
                "点击被系统拦了：小米/HyperOS 需要打开「开发者选项 → USB 调试（安全设置）」"
                "（会要求登录小米账号并插卡）。错误：%s" % err.strip()[:120]
            )
        return code == 0

    def exec_out(self, cmd, timeout=30):
        """adb exec-out：注意它属于 adb 子命令，不能包在 shell 里"""
        try:
            p = subprocess.run(self._base() + ["exec-out", cmd], capture_output=True, timeout=timeout)
            return p.stdout, p.stderr.decode("utf-8", "replace"), p.returncode
        except FileNotFoundError:
            raise RuntimeError("找不到 adb，请检查 adb 路径")
        except subprocess.TimeoutExpired:
            return b"", "timeout", 124

    def close_ui(self):
        self.shell("rm -f %s %s" % (SHOT_REMOTE, UI_REMOTE))

    def cleanup(self):
        """退出前调用：删掉手机端临时文件，并还原常亮设置。可重复调用。"""
        try:
            self.shell("rm -f %s %s" % (SHOT_REMOTE, UI_REMOTE))
        except Exception:
            pass
        if self._orig_stayon is not None:
            try:
                cur, _, _ = self.shell("settings get global stay_on_while_plugged_in")
                if (cur.strip() or "0") != self._orig_stayon:
                    self.shell("settings put global stay_on_while_plugged_in %s" % self._orig_stayon)
            except Exception:
                pass
            self._orig_stayon = None

    def close(self):
        """显式收尾：清理 + 从退出钩子注销"""
        self.cleanup()
        try:
            atexit.unregister(self.cleanup)
        except Exception:
            pass

    def screencap(self, fresh=False):
        """截图，0.35s 内复用；exec-out 失败时自动改用「先存手机再取回」"""
        now = time.time()
        if not fresh and self._shot_cache[1] is not None and now - self._shot_cache[0] < self._shot_ttl:
            return self._shot_cache[1]

        data, err, code = self.exec_out("screencap -p")
        if code != 0 or len(data) < 1024:
            # 兜底：部分机型 exec-out 不可用；只写 /data/local/tmp，取回后立即删
            self.shell("screencap -p %s" % SHOT_REMOTE)
            try:
                data, err, code = self.exec_out("cat %s" % SHOT_REMOTE)
            finally:
                # 无论取回成功与否都删，绝不在手机留截图
                self.shell("rm -f %s" % SHOT_REMOTE)
        if code != 0 or len(data) < 1024:
            raise RuntimeError("截屏失败：%s" % (err.strip()[:100] or "返回数据为空"))
        from PIL import Image
        img = Image.open(io.BytesIO(data)).convert("RGB")
        if img.width > 1500:  # 缩小一半给 OCR 提速，坐标再按比例还原
            img = img.resize((img.width // 2, img.height // 2))
        self._shot_cache = (now, img)
        return img

    def ui_nodes(self):
        """uiautomator 节点树；失败返回 []"""
        cmd = ("uiautomator dump --compressed %s >/dev/null 2>&1; cat %s; rm -f %s"
               % (UI_REMOTE, UI_REMOTE, UI_REMOTE))
        out, err, code = self.shell(cmd, timeout=25)
        if "<" not in out:
            return []
        try:
            root = ET.fromstring(out[out.find("<"):])
        except Exception:
            return []
        nodes = []
        for n in root.iter("node"):
            text = (n.get("text") or "").strip()
            desc = (n.get("content-desc") or "").strip()
            b = n.get("bounds") or ""
            m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", b)
            if not m:
                continue
            x1, y1, x2, y2 = map(int, m.groups())
            nodes.append({
                "text": text,
                "desc": desc,
                "x": (x1 + x2) // 2,
                "y": (y1 + y2) // 2,
                "bounds": (x1, y1, x2, y2),
            })
        return nodes

    # ---------- 找字 ----------
    def find(self, keywords, region=None, ocr=True, dump=None, tree=False, img=None):
        """找字：OCR（区域裁切，约 0.4s）为主；节点树兜底。
        img：外部传入已截好的画面，一轮多处查找共用一张图，避免重复截图（单次约 1.1s）。"""
        w, h = self.screen_size()
        if ocr:
            shot = img if img is not None else self.screencap()
            hit = OcrEngine.find(shot, keywords, region, w, h)
            if hit:
                return hit
        if tree or dump:
            nodes = dump if dump is not None else self.ui_nodes()
            for n in nodes:
                for kw in keywords:
                    if kw_match(n["text"], kw) or kw_match(n["desc"], kw):
                        if in_region(n["x"], n["y"], region, w, h):
                            return {"text": n["text"] or n["desc"], "cx": n["x"], "cy": n["y"], "src": "ui"}
        return None

    def scan(self, img, region=None):
        """复用已截好的图做一次 OCR，返回区域内全部文字。"""
        w, h = self.screen_size()
        return OcrEngine.scan(img, region, w, h)

    @staticmethod
    def pick(items, keywords):
        """从 OCR 结果里挑第一个匹配关键词的（不触发新截图/OCR）。"""
        if not items:
            return None
        for hit in items:
            for kw in keywords:
                if kw_match(hit.get("text", ""), kw):
                    return hit
        return None

    def find_all_texts(self, limit=60):
        nodes = self.ui_nodes()
        out = []
        for n in nodes:
            t = n["text"] or n["desc"]
            if t:
                out.append("%s @(%d,%d)" % (t[:24], n["x"], n["y"]))
        return out[:limit]

    # ---------- 应用 ----------
    def detect_pkg(self):
        out, _, _ = self.shell("pm list packages")
        found = [line.split(":", 1)[1].strip() for line in out.splitlines() if ":" in line]
        # 配置里显式指定的包名优先
        if self.package:
            if self.package in found:
                self.pkg = self.package
                return self.pkg
            self.log("配置的包名 %s 未安装，改用自动探测" % self.package)
        for p in PKG_CANDIDATES:
            if p in found:
                self.pkg = p
                return p
        guessed = [p for p in found if ("luna" in p or "soda" in p or "qishui" in p)]
        self.pkg = guessed[0] if guessed else PKG_CANDIDATES[0]
        return self.pkg

    def start_app(self, pkg=None):
        pkg = pkg or self.pkg or self.detect_pkg()
        self.shell("input keyevent 224")          # 唤醒
        self.shell("wm dismiss-keyguard")         # 解锁
        self.shell("monkey -p %s -c android.intent.category.LAUNCHER 1" % pkg)
        time.sleep(0.5)
        return pkg

    def current_focus(self):
        out, _, _ = self.shell("dumpsys window")
        m = re.search(r"mFocusedApp=ActivityRecord\{[^\n]*? (\S+/\S+)", out)
        if m:
            return m.group(1)
        m = re.search(r"mCurrentFocus=Window\{[^\n]*? (\S+/\S+)\}", out)
        return m.group(1) if m else ""


# ============================== OCR 兜底 ==============================
class OcrEngine:
    _engine = None
    _broken = False
    _checked = False

    @classmethod
    def available(cls):
        if not cls._checked:
            cls._checked = True
            try:
                import rapidocr_onnxruntime  # noqa: F401
            except Exception:
                cls._broken = True
        return not cls._broken

    @classmethod
    def _get(cls):
        if cls._engine is None:
            from rapidocr_onnxruntime import RapidOCR
            cls._engine = RapidOCR()
        return cls._engine

    @classmethod
    def scan(cls, img, region, w, h):
        """一次 OCR 识别区域内的全部文字，返回 [{text,cx,cy,score}, ...]。
        一次识别可供多组关键词复用，避免同一张图反复跑 OCR。"""
        if not cls.available():
            return []
        try:
            import numpy as np
            engine = cls._get()
            if region:
                bx = (int(img.width * region[0]), int(img.height * region[1]),
                      int(img.width * region[2]), int(img.height * region[3]))
                if bx[2] - bx[0] < 8 or bx[3] - bx[1] < 8:
                    return []
                crop, ox, oy = img.crop(bx), bx[0], bx[1]
            else:
                crop, ox, oy = img, 0, 0
            up = 2 if crop.width < 520 else 1
            work = crop.resize((crop.width * up, crop.height * up)) if up > 1 else crop
            res, _ = engine(np.array(work))
            if not res:
                return []
            sx, sy = w / img.width, h / img.height
            out = []
            for box, text, score in res:
                if score is not None and score < 0.5:
                    continue
                cx = int((ox + sum(p[0] for p in box) / len(box) / up) * sx)
                cy = int((oy + sum(p[1] for p in box) / len(box) / up) * sy)
                if not in_region(cx, cy, region, w, h):
                    continue
                out.append({"text": text, "cx": cx, "cy": cy, "score": score})
            return out
        except Exception:
            return []

    @classmethod
    def find(cls, img, keywords, region, w, h):
        for hit in cls.scan(img, region, w, h):
            for kw in keywords:
                if kw_match(hit["text"], kw):
                    return hit
        return None


# ============================== 业务动作 ==============================
class QishuiBot:
    def __init__(self, dev, log, on_event=None, on_frame=None):
        self.dev = dev
        self.log = log
        self.on_event = on_event      # UI 事件回调：on_event(kind, **data)
        self.on_frame = on_frame      # 实时预览回调：复用已截画面，不额外截图
        self.stop_flag = False
        self.success = 0
        self.rounds = 0

    def _emit(self, kind, **data):
        if self.on_event:
            try:
                self.on_event(kind, **data)
            except Exception:
                pass

    def _frame(self, img):
        if self.on_frame:
            try:
                self.on_frame(img)
            except Exception:
                pass

    # ---- 基础动作 ----
    def click(self, x, y, desc):
        self.log("  点击「%s」(%d, %d)" % (desc, x, y))
        self.dev.tap(x, y)
        time.sleep(0.3)

    def click_hit(self, hit, desc):
        self.click(hit["cx"], hit["cy"], desc)

    def wait_text(self, keywords, region=None, timeout=10, poll=0.5, ocr=True):
        """在超时时间内轮询找字；OCR 每 3 次才跑一遍，省性能"""
        deadline = time.time() + timeout
        i = 0
        while time.time() < deadline and not self.stop_flag:
            i += 1
            hit = self.dev.find(keywords, region, ocr=ocr and (i % 3 == 1))
            if hit:
                return hit
            time.sleep(poll)
        return None

    def close_popups(self, max_rounds=3):
        """全局弹窗清理：会员续费 / 领时长 / 继续观看 之类"""
        w, h = self.dev.screen_size()
        for _ in range(max_rounds):
            try:
                hit = self.dev.find(KW_POPUP_CLOSE)
                if hit and (hit.get("cx", 0) < w * 0.35 or hit.get("cy", 0) > h * 0.55):
                    self.click_hit(hit, "弹窗关闭")
                    time.sleep(0.4)
                    continue
                hit = self.dev.find(KW_CONTINUE, REGION_CONTINUE)
                if hit:
                    self.click_hit(hit, "继续观看(中间区)")
                    time.sleep(1.2)
                    continue
            except Exception as e:
                # 弹窗清理失败不该拖垮整个流程
                self.log("  弹窗清理跳过：%s" % e)
            return

    # ---- 阶段一：启动 + 跳过开屏 ----
    def launch(self):
        self._emit("stage", stage=1, text="启动应用")
        self.log("阶段 1/4：唤醒并启动汽水音乐（包名 %s）" % (self.dev.pkg or "自动探测"))
        self.dev.start_app()
        time.sleep(0.8)
        self.skip_splash()

    def skip_splash(self, timeout=8):
        self.log("阶段 1/4：尝试跳开屏广告")
        start = time.time()
        deadline = start + timeout
        tried_tree = False
        while time.time() < deadline and not self.stop_flag:
            hit = self.dev.find(KW_SPLASH, REGION_SPLASH_SKIP)
            if hit:
                self.click_hit(hit, "开屏跳过")
                self.log("  已跳过开屏广告（%s）" % hit.get("src", "ocr"))
                return True
            # OCR 迟迟认不出时，用节点树兜底一次（约 11s，只试一次）
            if not tried_tree and time.time() - start > 2.5:
                tried_tree = True
                hit = self.dev.find(KW_SPLASH, REGION_SPLASH_SKIP, ocr=False, tree=True)
                if hit:
                    self.click_hit(hit, "开屏跳过(节点树)")
                    self.log("  已跳过开屏广告（节点树）")
                    return True
            time.sleep(0.4)
        self.log("  没扫到开屏广告（可能没广告或已进入首页），继续")
        return False

    # ---- 可选：自动找广告入口 ----
    def auto_entry(self):
        self.log("阶段 2/4：自动寻找时长广告入口")
        # 优先找任务中心页的「领时长」绿色按钮（进的是时长广告，不是金币广告）
        hit = self.dev.find(KW_DURATION, REGION_DURATION_BTN, ocr=True)
        if not hit:
            hit = self.dev.find(KW_DURATION, None, ocr=True)
        if not hit:
            # 兼容旧版播放页的「免 / 免费听」入口
            hit = self.dev.find(KW_ENTRY, REGION_ENTRY, ocr=True)
        if not hit:
            self.log("  没找到「领时长 / 免费听」入口，请你手动进一个时长广告")
            return False
        self.click_hit(hit, "时长入口(%s)" % hit.get("text", ""))
        return True

    # ---- 拦截：广告里「Xs后进入直播间丨取消」，点取消不进直播间 ----
    def block_live_entry(self, img=None):
        shot = img if img is not None else self.dev.screencap()
        hint = self.dev.find(["进入直播间", "后进入直播"], REGION_LIVE_ENTER, ocr=True, img=shot)
        if not hint:
            return False
        # 同一行找「取消」
        cancel = self.dev.find(["取消"], REGION_LIVE_ENTER, ocr=True, img=shot)
        w, h = self.dev.screen_size()
        if cancel:
            self.log("  检测到即将进入直播间 → 点「取消」拦截")
            self.click_hit(cancel, "拦截进入直播间")
        else:
            self.log("  检测到即将进入直播间 → 点取消兜底")
            self.click(int(w * 0.62), int(h * 0.67), "拦截进入直播间(兜底)")
        time.sleep(0.8)
        return True

    # ---- 直播间广告处理：逐步退到广告，直到没有直播间残留 ----
    def handle_live_room(self, img=None):
        shot = img if img is not None else self.dev.screencap()
        w, h = self.dev.screen_size()

        # 情况 A：退出直播间后弹出的「为你精选以下直播」推荐页 → 点「退出不看了」
        reco = self.dev.scan(shot, REGION_LIVE_RECO)
        if self.dev.pick(reco, ["为你精选以下直播", "浏览更多直播"]):
            quit_hit = self.dev.pick(reco, ["退出不看了"])
            if quit_hit:
                self.log("  直播间推荐页 → 点「退出不看了」彻底退出")
                self.click_hit(quit_hit, "退出直播推荐页")
            else:
                self.click(int(w * 0.5), int(h * 0.95), "退出直播推荐页(兜底)")
            time.sleep(1.0)
            return True

        # 情况 B：正在直播间里 → 点右上角 × 退出
        top = self.dev.scan(shot, REGION_LIVE_HINT)
        if self.dev.pick(top, ["更多直播", "本场点赞", "人气榜", "小时榜"]):
            self.log("  在直播间 → 点右上角 × 退出")
            self.click(int(w * 0.955), int(h * 0.085), "退出直播间")
            time.sleep(1.0)
            return True

        return False

    # ---- 挽留弹窗：「再看20秒继续解锁 第15日免费听」→ 点红色「继续观看」----
    def handle_unlock_popup(self, img=None):
        shot = img if img is not None else self.dev.screencap()
        area = self.dev.scan(shot, REGION_UNLOCK_BTN)
        # 挽留弹窗独有：中部有「继续观看」按钮 + 「继续解锁/再看X秒」文案
        # 注意排除奖励弹窗（它含「领取奖励」而非「继续观看」）
        has_btn = self.dev.pick(area, ["继续观看"])
        has_hint = self.dev.pick(area, KW_UNLOCK_HINT)
        if not has_btn or not has_hint:
            return False
        self.log("  挽留弹窗「继续解锁时长」→ 点「继续观看」")
        self.click_hit(has_btn, "继续观看(解锁时长)")
        time.sleep(1.0)
        return True

    # ---- 自救：广告落地页/下载诱导页，点右上角关闭回到播放页 ----
    def handle_ad_landing(self, img=None):
        """识别到广告下载落地页时，点右上角「继续观看」回到倒计时广告。
        只用「继续观看」精确判定——倒计时广告页顶部是「XX秒后可领奖励×」，
        也含「×」，若用裸×会误把倒计时页关掉，导致永远领不到奖。
        返回 True 表示处理过。"""
        shot = img if img is not None else self.dev.screencap()
        # 只在右上角精确识别「继续观看」才算落地页
        # （倒计时页是「秒后可领奖励×」，不含「继续观看」，不会误触发）
        top = self.dev.scan(shot, REGION_AD_TOPRIGHT)
        cont = self.dev.pick(top, ["继续观看"])
        if not cont:
            return False
        self.log("  广告下载页 → 点右上角「%s」回到广告" % cont.get("text", "继续观看"))
        self.click_hit(cont, "关闭广告落地页")
        time.sleep(1.2)
        return True

    # ---- 自救：签到/领金币弹窗是干扰，点弹窗外关闭回播放页 ----
    def handle_coin_popup(self, img=None):
        """检测到「明日签到/领金币」弹窗时，点弹窗下方的 × 关闭它，
        回到播放页去找真正的「免费听时长」入口（金币广告不是我们要的）。
        返回 True 表示处理过。"""
        shot = img if img is not None else self.dev.screencap()
        page = self.dev.scan(shot, None)
        if not self.dev.pick(page, KW_COIN_PAGE):
            return False
        w, h = self.dev.screen_size()
        # 签到弹窗下方的圆形 × 关闭按钮（实测在 x≈50%, y≈66%）
        # 不用 KW_CLOSE 的裸×：避免误点弹窗内其他×；优先精确点这个位置
        self.log("  检测到签到/领金币弹窗（非时长入口）→ 关闭它回播放页")
        self._emit("stage", stage=2, text="关闭金币弹窗")
        self.click(int(w * 0.50), int(h * 0.66), "关闭签到弹窗")
        time.sleep(1.2)
        return True

    # ---- 阶段三：等「领取成功」 ----
    def wait_claim(self, timeout=45):
        self._emit("stage", stage=3, text="等待广告结束")
        self.log("阶段 3/4：等待广告结束（每轮最多 %ds）" % timeout)
        deadline = time.time() + timeout
        wait_start = time.time()
        last_tick = 0
        live_checked = 0
        coin_checked = 0
        landing_checked = 0
        live_entry_checked = 0
        unlock_checked = 0
        while time.time() < deadline and not self.stop_flag:
            # 一次截图 + 一次 OCR，多处复用，避免每轮重复截图（单次约 1.1s）
            img = self.dev.screencap()
            self._frame(img)
            texts = self.dev.scan(img, REGION_CLAIM_TOP)

            # 最高优先：已经在直播间 → 点右上角 × 退出（否则永远等不到领取成功）
            if time.time() - live_checked > 1.5:
                live_checked = time.time()
                if self.handle_live_room(img):
                    continue

            # 次高优先：广告里「Xs后进入直播间丨取消」→ 点取消拦截，别进直播间
            if time.time() - live_entry_checked > 1.5:
                live_entry_checked = time.time()
                if self.block_live_entry(img):
                    continue

            hit = self.dev.pick(texts, KW_CLAIM)
            if hit:
                self.log("  看到「%s」→ 广告结束" % hit.get("text", "领取成功"))
                return hit
            # 挽留弹窗「再看20秒继续解锁」→ 点「继续观看」（独立节流 2s）
            if time.time() - unlock_checked > 2:
                unlock_checked = time.time()
                if self.handle_unlock_popup(img):
                    continue
            # 广告落地页/下载诱导页：点右上角关闭回到播放页（节流 3s）
            if time.time() - landing_checked > 3:
                landing_checked = time.time()
                if self.handle_ad_landing(img):
                    continue
            # 卡在签到/领金币弹窗：等待 6s 后（正常广告快结束了就不打扰）
            # 每隔 ~4s 全屏扫一次，关闭它回播放页
            if time.time() - wait_start > 6 and time.time() - coin_checked > 4:
                coin_checked = time.time()
                if self.handle_coin_popup(img):
                    continue
            cd = self.dev.pick(texts, KW_COUNTDOWN)
            if cd and time.time() - last_tick > 3:
                self.log("  倒计时中：%s" % cd.get("text", ""))
                self._emit("countdown", text=cd.get("text", ""))
                last_tick = time.time()
            time.sleep(LOOP_INTERVAL)
        return None

    # ---- 阶段四：领取 ----
    def claim(self, claim_hit=None):
        """点掉「领取成功×」完成本轮。
        实测本版本汽水音乐：点它后自动进入下一条广告倒计时（一步领取），
        没有单独的「领取奖励」弹窗；旧版 iOS 的两步流程不适用。
        兼容：若仍出现「领取奖励」弹窗，也顺手点掉。"""
        self._emit("stage", stage=4, text="领取时长")
        self.log("阶段 4/4：点「领取成功」完成本轮")
        hit = claim_hit
        if not hit:
            hit = self.dev.find(KW_CLAIM, REGION_CLAIM_TOP)
        if not hit:
            hit = self.dev.find(KW_CLAIM, REGION_CLAIM_TOP, ocr=False, tree=True)
        if not hit:
            self.log("  没找到「领取成功」，本轮放弃")
            return False
        self.click_hit(hit, "领取成功")
        time.sleep(1.0)

        # 点顶部「领取成功×」后会弹「再看1个视频提前得 第X日免费听」奖励弹窗，
        # 点中部红色「领取奖励」才是真正领时长；只在该弹窗存在时点。
        reward = self.dev.find(["领取奖励"], REGION_UNLOCK_BTN, ocr=True)
        if reward:
            self.click_hit(reward, "领取奖励(领时长)")
            time.sleep(1.0)

        # 判定成功：出现新倒计时或界面不再是领取态
        img = self.dev.screencap(fresh=True)
        top = self.dev.scan(img, REGION_CLAIM_TOP)
        if self.dev.pick(top, KW_COUNTDOWN) or not self.dev.pick(top, KW_CLAIM):
            self.log("  已进入下一条广告，本轮领取成功")
            return True
        self.log("  状态未变化，按已领取处理")
        return True

    # ---- 主循环 ----
    def run(self, max_rounds=MAX_LOOP_COUNT, idle_limit=MAX_IDLE_ROUNDS, auto_entry=False):
        self.dev.connect()
        self.dev.screen_size()
        model, ver = self.dev.info()
        self.log("设备：%s（Android %s）分辨率 %dx%d" % (model, ver, self.dev.w, self.dev.h))
        self.dev.detect_pkg()
        self.dev.ensure_awake()
        self.log("屏幕：已唤醒并保持常亮 ✅")
        ok, err = self.dev.probe_tap()
        if not ok:
            self.log("❌ 点击通道被系统拦截，脚本就算跑起来也点不动，先停下。")
            self.log("   请到手机「设置 → 更多设置 → 开发者选项」打开「USB 调试（安全设置）」")
            self.log("   （该项需要登录小米账号 + 插 SIM 卡才能打开），然后重新运行。")
            self.log("   系统原始报错：%s" % (err or "未知"))
            return 0
        self.log("点击通道：可用 ✅")
        self.launch()
        self.log("当前前台：%s" % (self.dev.current_focus() or "未知"))
        self.close_popups()
        if auto_entry:
            self.auto_entry()
        else:
            self.log("阶段 2/4：请现在在手机上手动进入第一个激励广告，脚本会自动接管后续所有轮次")

        idle = 0
        run_start = time.time()
        while self.rounds < max_rounds and not self.stop_flag:
            self.rounds += 1
            round_start = time.time()
            self._emit("round", round=self.rounds, success=self.success, idle=idle)
            self.log("---- 第 %d 轮 ----" % self.rounds)
            claim_hit = self.wait_claim(timeout=45)
            if not claim_hit:
                idle += 1
                self._emit("idle", round=self.rounds, idle=idle, limit=idle_limit)
                self.log("  本轮无广告（连续 %d/%d）" % (idle, idle_limit))
                if idle >= idle_limit:
                    self.log("连续 %d 轮没领到，判定当日额度用完，结束" % idle_limit)
                    break
                self.close_popups()
                time.sleep(1.2)
                continue
            if self.claim(claim_hit=claim_hit):
                self.success += 1
                idle = 0
                elapsed = time.time() - round_start
                avg = (time.time() - run_start) / self.success
                self._emit("success", round=self.rounds, success=self.success,
                           elapsed=elapsed, avg=avg)
                self.log("  第 %d 轮领取成功，累计 %d 次" % (self.rounds, self.success))
            else:
                idle += 1
                self._emit("idle", round=self.rounds, idle=idle, limit=idle_limit)
                self.log("  第 %d 轮领取失败（连续 %d/%d）" % (self.rounds, idle, idle_limit))
                if idle >= idle_limit:
                    break
            time.sleep(0.5)

        self.log("结束：共成功领取 %d 次（跑过 %d 轮）" % (self.success, self.rounds))
        self._emit("done", success=self.success, rounds=self.rounds)
        return self.success


# ============================== 诊断 ==============================
def diagnose(dev, log):
    log("========== 设备诊断 ==========")
    dev.connect()
    dev.screen_size()
    model, ver = dev.info()
    log("机型：%s  Android %s" % (model, ver))
    log("分辨率：%dx%d" % (dev.w, dev.h))
    out, _, _ = dev.shell("pm list packages")
    found = [l.split(":", 1)[1] for l in out.splitlines() if ":" in l]
    pkg = dev.detect_pkg()
    if pkg in found:
        log("汽水音乐包名：%s ✅" % pkg)
    else:
        log("没找到汽水音乐包名（候选：%s），请确认已安装，或手动改 PKG_CANDIDATES" % ", ".join(PKG_CANDIDATES))
    log("当前前台：%s" % (dev.current_focus() or "未知"))

    # 屏幕状态（锁屏会导致截图全黑，是常见“找不到按钮”的原因）
    try:
        bright = dev.ensure_awake()
        log("屏幕：已唤醒并保持常亮 ✅（亮度 %.0f）" % bright)
    except Exception as e:
        log("屏幕：❌ %s" % e)

    # 点击通道测试（点左上角 1,1，肉眼无感）
    ok, err = dev.probe_tap()
    if ok:
        log("点击通道：可用 ✅")
    else:
        log("点击通道：不可用 ❌ 被 HyperOS 拦截")
        log("  解决：设置 → 更多设置 → 开发者选项 → 打开「USB 调试（安全设置）」（需登录小米账号 + 插卡）")
        log("  系统报错：%s" % err)

    log("OCR 兜底：%s" % ("已安装 ✅" if OcrEngine.available() else "未安装（只靠节点树，自绘界面可能识别不到）"))
    texts = dev.find_all_texts()
    log("当前界面能读到的文字（前 %d 条）：" % len(texts))
    for t in texts:
        log("   - " + t)
    if not texts:
        log("   （节点树为空：界面前台不是汽水音乐，或界面完全是自绘的，需要 OCR 兜底）")
    log("========== 诊断结束 ==========")


# ============================== 自检（无设备）==============================
def selftest():
    ok = True
    log = Logger()
    log("自检 1：区域换算")
    assert in_region(900, 100, REGION_SPLASH_SKIP, 1080, 2400) is True
    assert in_region(300, 100, REGION_SPLASH_SKIP, 1080, 2400) is False
    log("  ✅ 区域过滤正常")

    log("自检 2：关键词匹配")
    assert kw_match("5秒后可领取", "秒后可领取")
    assert kw_match("跳过广告 3", "跳过")
    assert kw_match("×", "[×✕✖]")
    log("  ✅ 关键词/正则匹配正常")

    log("自检 3：节点树解析")
    sample = ('<?xml version="1.0" encoding="UTF-8"?><hierarchy rotation="0">'
              '<node text="领取成功" bounds="[760,120][980,180]" content-desc=""/>'
              '<node text="" content-desc="跳过广告 5s" bounds="[900,60][1040,140]"/></hierarchy>')
    root = ET.fromstring(sample)
    hits = []
    for n in root.iter("node"):
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", n.get("bounds"))
        hits.append(((n.get("text") or ""), m.groups()))
    assert hits[0][0] == "领取成功" and len(hits) == 2
    log("  ✅ 节点解析正常")

    log("自检 4：一次 OCR 多组匹配")
    fake = [{"text": "5秒后可领取", "cx": 800, "cy": 120},
            {"text": "领取成功", "cx": 900, "cy": 100}]
    assert Device.pick(fake, KW_COUNTDOWN)["cx"] == 800
    assert Device.pick(fake, KW_CLAIM)["cx"] == 900
    assert Device.pick(fake, KW_LIVE) is None
    log("  ✅ 单次识别多组关键词匹配正常")

    log("自检 5：依赖")
    try:
        import PIL
        log("  ✅ Pillow %s" % PIL.__version__)
    except Exception:
        log("  ❌ 缺 Pillow（pip install pillow）")
        ok = False
    log("  %s OCR(RapidOCR)" % ("✅ 已安装" if OcrEngine.available() else "⚠️ 未安装（可选）"))

    log("自检 6：配置写入")
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), CONFIG_NAME)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"adb": "adb", "serial": "", "package": "",
                       "max_rounds": MAX_LOOP_COUNT, "stay_on": STAY_ON_ENABLED}, f, ensure_ascii=False)
        log("  ✅ 写出 %s" % path)
    except Exception as e:
        log("  ❌ %s" % e)
        ok = False

    log("自检结果：%s" % ("全部通过" if ok else "有失败项"))
    return ok


# ============================== GUI ==============================
def run_gui(state):
    import tkinter as tk
    from tkinter import messagebox
    import threading

    root = tk.Tk()
    root.title("汽水音乐 · 安卓版自动领时长")
    root.geometry("880x650")
    root.minsize(780, 560)
    root.configure(bg="#0e1016")

    # 现代深色主题调色板
    P = {
        "bg": "#0e1016", "panel": "#191c26", "panel2": "#222634",
        "text": "#e8ebf2", "muted": "#8b93a7", "accent": "#7c6cff",
        "cyan": "#4dd0e1", "green": "#37d67a", "yellow": "#ffc542",
        "red": "#ff5c7a",
    }
    def F(sz, bold=False):
        return ("Microsoft YaHei UI", sz, "bold" if bold else "normal")

    # ---- 顶部标题 ----
    header = tk.Frame(root, bg=P["panel"], height=72)
    header.pack(fill="x")
    tk.Frame(header, bg=P["accent"], width=5).pack(side="left", fill="y")
    titlebox = tk.Frame(header, bg=P["panel"])
    titlebox.pack(side="left", padx=16, pady=12)
    tk.Label(titlebox, text="汽水音乐 · 自动领时长", bg=P["panel"], fg=P["text"],
             font=F(16, True)).pack(anchor="w")
    tk.Label(titlebox, text="Android  ·  ADB + OCR  ·  Dashboard", bg=P["panel"],
             fg=P["muted"], font=F(9)).pack(anchor="w")
    status_var = tk.StringVar(value="就绪")
    status_lbl = tk.Label(header, textvariable=status_var, bg=P["panel2"],
                          fg=P["muted"], font=F(10, True), padx=12, pady=6)
    status_lbl.pack(side="right", padx=16)

    # ---- 统计卡片 ----
    statbar = tk.Frame(root, bg=P["bg"])
    statbar.pack(fill="x", padx=16, pady=(14, 6))

    def make_card(parent, title, value, color):
        card = tk.Frame(parent, bg=P["panel"], padx=14, pady=10)
        card.pack(side="left", fill="both", expand=True, padx=(0, 10))
        tk.Frame(card, bg=color, height=3).pack(fill="x", pady=(0, 8))
        tk.Label(card, text=title, bg=P["panel"], fg=P["muted"], font=F(9)).pack(anchor="w")
        v = tk.Label(card, text=value, bg=P["panel"], fg=color, font=F(17, True))
        v.pack(anchor="w")
        return v

    v_round = make_card(statbar, "当前轮次", "0", P["cyan"])
    v_success = make_card(statbar, "成功领取", "0", P["green"])
    v_stage = make_card(statbar, "当前阶段", "待机", P["accent"])
    v_state = make_card(statbar, "运行状态", "就绪", P["yellow"])

    # ---- 阶段进度 ----
    stagebar = tk.Frame(root, bg=P["bg"])
    stagebar.pack(fill="x", padx=16, pady=(2, 6))
    stage_names = ["1  启动应用", "2  进入广告", "3  等待结束", "4  领取奖励"]
    stage_cards = []
    for name in stage_names:
        c = tk.Frame(stagebar, bg=P["panel2"], padx=8, pady=7)
        c.pack(side="left", fill="both", expand=True, padx=(0, 8))
        lbl = tk.Label(c, text=name, bg=P["panel2"], fg=P["muted"], font=F(10, True))
        lbl.pack()
        stage_cards.append((c, lbl))

    # ---- 日志区 ----
    logwrap = tk.Frame(root, bg=P["panel"])
    logwrap.pack(fill="both", expand=True, padx=16, pady=6)
    tk.Label(logwrap, text="运行日志", bg=P["panel"], fg=P["muted"],
             font=F(9)).pack(anchor="w", padx=12, pady=(8, 2))
    txt = tk.Text(logwrap, wrap="word", font=("Consolas", 9), bg="#12151d",
                  fg=P["text"], insertbackground=P["text"], relief="flat",
                  padx=10, pady=8)
    txt.pack(fill="both", expand=True, padx=8, pady=(0, 8))
    sc = tk.Scrollbar(txt, command=txt.yview)
    sc.pack(side="right", fill="y")
    txt.configure(yscrollcommand=sc.set)
    txt.tag_config("info", foreground="#c8cede")
    txt.tag_config("ok", foreground=P["green"])
    txt.tag_config("warn", foreground=P["yellow"])
    txt.tag_config("err", foreground=P["red"])
    txt.tag_config("stage", foreground=P["cyan"], font=("Consolas", 9, "bold"))
    txt.tag_config("round", foreground=P["accent"], font=("Consolas", 9, "bold"))

    # ---- 控制栏 ----
    ctrl = tk.Frame(root, bg=P["bg"])
    ctrl.pack(fill="x", padx=16, pady=(6, 14))

    def mkbtn(text, color, cmd):
        return tk.Button(ctrl, text=text, command=cmd, bg=color, fg="#ffffff",
                         font=F(10, True), relief="flat", padx=13, pady=6,
                         activebackground=color, cursor="hand2", bd=0)

    mkbtn("● 开始刷时长", P["green"], lambda: do_run()).pack(side="left", padx=(0, 8))
    mkbtn("设备诊断", P["cyan"], lambda: do_diag()).pack(side="left", padx=(0, 8))
    mkbtn("■ 停止", P["red"], lambda: do_stop()).pack(side="left", padx=(0, 8))
    mkbtn("清空日志", P["panel2"], lambda: txt.delete("1.0", "end")).pack(side="left", padx=(0, 8))

    var_auto = tk.BooleanVar(value=False)
    tk.Checkbutton(ctrl, text="自动找入口", variable=var_auto, bg=P["bg"],
                   fg=P["text"], selectcolor=P["panel2"], activebackground=P["bg"],
                   font=F(9)).pack(side="left", padx=(8, 4))
    tk.Label(ctrl, text="轮数", bg=P["bg"], fg=P["muted"], font=F(9)).pack(side="left", padx=(8, 2))
    var_rounds = tk.StringVar(value=str(CONFIG_MAX["value"]))
    tk.Spinbox(ctrl, from_=1, to=200, width=5, textvariable=var_rounds,
               bg=P["panel2"], fg=P["text"], font=F(9), relief="flat").pack(side="left")

    # ---- 事件与日志队列（工作线程只入队，主线程消费）----
    q = queue.Queue()
    log_holder = {"bot": None, "thread": None, "dev": None}

    def log(line):
        q.put(("log", line))

    def on_event(kind, **data):
        q.put(("event", kind, data))

    def classify(line):
        if any(k in line for k in ("❌", "失败", "出错", "异常", "拦截", "错误")):
            return "err"
        if "✅" in line or "成功" in line:
            return "ok"
        if any(k in line for k in ("⚠", "无广告", "连续", "跳过", "没找到", "未等到")):
            return "warn"
        if line.strip().startswith("---- 第"):
            return "round"
        if "阶段" in line:
            return "stage"
        return "info"

    def apply_event(kind, d):
        if kind == "stage":
            idx = int(d.get("stage", 0)) - 1
            v_stage.config(text=d.get("text", "处理中"))
            for i, (c, lbl) in enumerate(stage_cards):
                if i < idx:
                    c.config(bg=P["green"]); lbl.config(bg=P["green"], fg="#0e1016")
                elif i == idx:
                    c.config(bg=P["accent"]); lbl.config(bg=P["accent"], fg="#ffffff")
                else:
                    c.config(bg=P["panel2"]); lbl.config(bg=P["panel2"], fg=P["muted"])
        elif kind == "round":
            v_round.config(text=str(d.get("round", 0)))
        elif kind == "success":
            v_success.config(text=str(d.get("success", 0)))
        elif kind == "countdown":
            v_state.config(text="倒计时中")
        elif kind == "done":
            v_state.config(text="已完成")
            status_var.set("已完成")
            status_lbl.config(fg=P["green"])

    def drain():
        try:
            while True:
                item = q.get_nowait()
                if item[0] == "log":
                    line = item[1]
                    txt.insert("end", line + "\n", classify(line))
                    if int(txt.index("end-1c").split(".")[0]) > 3000:
                        txt.delete("1.0", "1000.0")
                    txt.see("end")
                elif item[0] == "event":
                    apply_event(item[1], item[2])
        except queue.Empty:
            pass
        root.after(80, drain)
    root.after(80, drain)

    def busy():
        return log_holder["thread"] is not None and log_holder["thread"].is_alive()

    def set_running(running):
        if running:
            status_var.set("运行中")
            status_lbl.config(fg=P["green"])
            v_state.config(text="运行中")
        else:
            status_lbl.config(fg=P["muted"])

    def do_diag():
        if busy():
            return
        log("")
        def job():
            dev = state["device"]()
            log_holder["dev"] = dev
            try:
                diagnose(dev, log)
            except Exception as e:
                log("诊断失败：%s" % e)
                log(traceback.format_exc(limit=2))
            finally:
                dev.close()
                log_holder["dev"] = None
                log_holder["thread"] = None
                log("已清理手机临时文件并还原设置。")
        log_holder["thread"] = threading.Thread(target=job, daemon=True)
        log_holder["thread"].start()

    def do_run():
        if busy():
            messagebox.showinfo("提示", "已经在跑了，先点停止")
            return
        log("")
        dev = state["device"]()
        log_holder["dev"] = dev
        bot = QishuiBot(dev, log, on_event=on_event)
        log_holder["bot"] = bot
        auto = var_auto.get()
        set_running(True)
        def job():
            try:
                bot.run(max_rounds=CONFIG_MAX["value"], auto_entry=auto)
            except Exception as e:
                log("运行出错：%s" % e)
                log(traceback.format_exc(limit=2))
            finally:
                dev.close()
                log_holder["dev"] = None
                log_holder["bot"] = None
                log_holder["thread"] = None
                set_running(False)
                log("已清理手机临时文件并还原设置。")
        log_holder["thread"] = threading.Thread(target=job, daemon=True)
        log_holder["thread"].start()

    def do_stop():
        if log_holder["bot"]:
            log_holder["bot"].stop_flag = True
            log("已请求停止（当前这一步做完就停）")

    def apply_rounds(*_):
        try:
            CONFIG_MAX["value"] = max(1, int(var_rounds.get()))
        except Exception:
            pass
    var_rounds.trace_add("write", apply_rounds)

    def on_close():
        if log_holder["bot"]:
            log_holder["bot"].stop_flag = True
        root.destroy()
    root.protocol("WM_DELETE_WINDOW", on_close)

    log("提示：先点「设备诊断」确认能读到界面文字，再点「开始刷时长」。")
    log("第一次用需要：手机开 USB 调试（安全设置）→ 插线 → 允许调试授权。")
    root.mainloop()


CONFIG_MAX = {"value": MAX_LOOP_COUNT}


# ============================== 入口 ==============================
def load_config():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), CONFIG_NAME)
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def run_webui(state, port=8765):
    """本地网页工作台：Python 后端 + 浏览器前端，替代 tkinter GUI。"""
    import base64
    import threading as _threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlparse, parse_qs

    root = os.path.dirname(os.path.abspath(__file__))
    html_path = os.path.join(root, "webui", "index.html")

    shared = {
        "rounds": 0, "success": 0, "avg": 0.0, "stage": None,
        "running": False, "done": False, "state": "就绪",
        "log": [], "events": [], "frame": None,
    }
    holders = {"bot": None, "dev": None, "thread": None, "count": 0}

    def push(line):
        shared["log"].append(line)
        if len(shared["log"]) > 4000:
            shared["log"] = shared["log"][-3000:]

    log = Logger(push)

    def on_event(kind, **data):
        if kind == "stage":
            shared["stage"] = {"stage": data.get("stage"), "text": data.get("text", "")}
        elif kind == "round":
            shared["rounds"] = data.get("round", 0)
            shared["done"] = False
            shared["events"].append({"kind": "round", "round": data.get("round"), "time": time.strftime("%H:%M:%S")})
        elif kind == "success":
            shared["success"] = data.get("success", 0)
            shared["avg"] = data.get("avg", 0.0)
            shared["events"].append({"kind": "ok", "round": data.get("round"), "time": "%.1fs" % data.get("elapsed", 0)})
        elif kind == "idle":
            shared["events"].append({"kind": "idle", "round": data.get("round"), "time": time.strftime("%H:%M:%S")})
        elif kind == "done":
            shared["done"] = True
            shared["running"] = False

    def on_frame(img):
        try:
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=72)
            shared["frame"] = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
        except Exception:
            pass

    def make_bot():
        dev = state["device"]()
        holders["dev"] = dev
        return QishuiBot(dev, log, on_event=on_event, on_frame=on_frame), dev

    def job_run(rounds, auto):
        try:
            bot, dev = make_bot()
            holders["bot"] = bot
            shared["running"] = True
            shared["done"] = False
            shared["state"] = "运行中"
            bot.run(max_rounds=rounds, auto_entry=auto)
        except Exception as e:
            log("运行出错：%s" % e)
            log(traceback.format_exc(limit=2))
        finally:
            try:
                holders["dev"].close()
            except Exception:
                pass
            holders["bot"] = None
            holders["dev"] = None
            shared["running"] = False
            shared["state"] = "就绪"

    def job_diag():
        try:
            dev = state["device"]()
            holders["dev"] = dev
            diagnose(dev, log)
        except Exception as e:
            log("诊断失败：%s" % e)
            log(traceback.format_exc(limit=2))
        finally:
            try:
                dev.close()
            except Exception:
                pass
            holders["dev"] = None

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="text/html; charset=utf-8"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/api/state":
                snap = dict(shared)
                events = shared["events"][-60:]
                snap["recent"] = events
                snap.pop("events", None)
                body = json.dumps(snap, ensure_ascii=False).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
                return
            if path in ("/", "/index.html"):
                try:
                    with open(html_path, "rb") as f:
                        self._send(200, f.read())
                except Exception as e:
                    self._send(500, str(e).encode("utf-8"), "text/plain; charset=utf-8")
                return
            self._send(404, b"not found", "text/plain; charset=utf-8")

        def do_POST(self):
            path = urlparse(self.path).path
            if path == "/api/start":
                if shared["running"]:
                    self._send(200, b'{"ok":false}', "application/json")
                    return
                q = parse_qs(urlparse(self.path).query)
                rounds = int(q.get("rounds", [CONFIG_MAX["value"]])[0])
                auto = q.get("auto", ["0"])[0] == "1"
                shared["log"] = []
                shared["events"] = []
                shared["frame"] = None
                t = _threading.Thread(target=job_run, args=(rounds, auto), daemon=True)
                holders["thread"] = t
                t.start()
                self._send(200, b'{"ok":true}', "application/json")
                return
            if path == "/api/diag":
                if shared["running"]:
                    self._send(200, b'{"ok":false}', "application/json")
                    return
                shared["log"] = []
                t = _threading.Thread(target=job_diag, daemon=True)
                t.start()
                self._send(200, b'{"ok":true}', "application/json")
                return
            if path == "/api/stop":
                if holders["bot"]:
                    holders["bot"].stop_flag = True
                    log("已请求停止（当前这一步做完就停）")
                self._send(200, b'{"ok":true}', "application/json")
                return
            self._send(404, b"not found", "text/plain; charset=utf-8")

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = "http://127.0.0.1:%d/" % port
    print("=" * 56, flush=True)
    print("  汽水音乐 · 时长工作台已启动", flush=True)
    print("  请在浏览器打开：" + url, flush=True)
    print("  关闭此窗口即可停止服务", flush=True)
    print("=" * 56, flush=True)

    # 尽量自动打开默认浏览器
    try:
        import webbrowser
        _threading.Thread(target=lambda: webbrowser.open(url), daemon=True).start()
    except Exception:
        pass

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if holders["bot"]:
            holders["bot"].stop_flag = True
        try:
            holders["dev"].close()
        except Exception:
            pass
        srv.server_close()


def main():
    ap = argparse.ArgumentParser(description="汽水音乐安卓版自动领听歌时长")
    ap.add_argument("--gui", action="store_true", help="图形界面（旧版 tkinter）")
    ap.add_argument("--web", action="store_true", help="本地网页工作台（默认）")
    ap.add_argument("--port", type=int, default=8765, help="网页工作台端口")
    ap.add_argument("--diag", action="store_true", help="设备诊断")
    ap.add_argument("--run", action="store_true", help="命令行直跑")
    ap.add_argument("--selftest", action="store_true", help="无设备自检")
    ap.add_argument("--adb", default=None, help="adb 路径")
    ap.add_argument("--serial", default=None, help="设备序列号")
    ap.add_argument("--auto-entry", action="store_true", help="自动寻找广告入口")
    ap.add_argument("--max-rounds", type=int, default=None, help="轮数上限")
    ap.add_argument("--idle", type=int, default=MAX_IDLE_ROUNDS, help="连续失败几轮后退出")
    ap.add_argument("--connect", default=None, help="无线调试地址 ip:port")
    args = ap.parse_args()

    cfg = load_config()
    adb = args.adb or cfg.get("adb") or "adb"
    serial = args.serial or cfg.get("serial") or None

    # 配置里可关闭「插线保持亮屏」（默认开启，退出时自动还原）
    global STAY_ON_ENABLED
    STAY_ON_ENABLED = bool(cfg.get("stay_on", DEFAULT_STAY_ON))

    log = Logger()
    if args.selftest:
        return 0 if selftest() else 1

    if args.connect:
        subprocess.run([adb, "connect", args.connect], capture_output=True, timeout=20)
        serial = args.connect

    # GUI/CLI 共用：轮数上限优先命令行，其次 config.json，最后默认值
    config_rounds = cfg.get("max_rounds") or MAX_LOOP_COUNT
    CONFIG_MAX["value"] = args.max_rounds or config_rounds

    def device():
        d = Device(log, adb=adb, serial=serial)
        d.package = cfg.get("package") or None
        return d

    state = {"device": device, "config": cfg}

    if args.gui:
        run_gui(state)
        return 0

    if args.web or len(sys.argv) == 1:
        run_webui(state, port=args.port)
        return 0

    dev = device()
    try:
        if args.diag:
            diagnose(dev, log)
            return 0
        bot = QishuiBot(dev, log)
        bot.run(max_rounds=CONFIG_MAX["value"],
                idle_limit=args.idle, auto_entry=args.auto_entry)
        return 0
    except KeyboardInterrupt:
        log("手动中断")
        return 130
    except Exception as e:
        log("出错：%s" % e)
        return 1
    finally:
        # 无论成功/失败/中断，都清理手机临时文件并还原设置
        dev.close()


if __name__ == "__main__":
    sys.exit(main())
