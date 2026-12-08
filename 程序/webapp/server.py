# -*- coding: utf-8 -*-
# --- lepao-research-notice v1 (do not remove; see LICENSE) ---
# 乐跑协议研究（Lepao Research） · https://github.com/dan-cun/lepao3
# Copyright (c) 2026 dan-cun · 技术讨论 QQ 1224145544（仅作技术讨论，不提供代打卡）
# 许可证 LRL-1.0（乐跑研究协议 1.0）：仅供学习 · 不可牟利 · 再发布须署名引用原始仓库 · 声明不得删除
# 删除或篡改本块即依 LRL-1.0 第三条自动终止授权；衍生版须继续以 LRL-1.0 授权并标注修改说明。
# --- end lepao-research-notice ---
"""webapp —— 乐跑网页控制台（登录 → 看数据 → 生成轨迹 → 提交）

启动：python webapp/server.py --port 8780
形态对标 bupt.run 那类「输入账号/凭证就能登进来看数据」的网页，但逻辑全部走本仓库自己的
v3 协议实现（不依赖任何第三方服务）。

登录方式：
  · Token 登录（推荐）—— 填 host / school_id / uid / token，直接可用
  · 账号密码登录 —— H5 面（PHPSESSID），只能查成绩，不能提交 v3 轨迹
"""
import argparse
import datetime
import json
import os
import random
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

from lplib import Session, V3Error, resolve_host, tcp_probe            # noqa: E402
from lepao import crypto                      # noqa: E402

DATA_DIR = os.path.join(REPO, "_private")
SESSION_FILE = os.path.join(DATA_DIR, "webapp_session.json")
INDEX = os.path.join(HERE, "index.html")

S = {"sess": None, "lock": threading.Lock()}

# 提交链当前走到哪一步 —— 异常时靠它告诉前端「卡在哪」。
# 没有它的话，后端一抛异常就是「连接被直接关掉、一个字节都不回」，
# 前端只能永远显示「提交中…」（校园网/宿舍网下最常见的就是这种假死）。
SUBMIT_STAGE = {"s": "", "t0": 0.0}


def _stage(name):
    SUBMIT_STAGE["s"] = name
    if not SUBMIT_STAGE["t0"]:
        SUBMIT_STAGE["t0"] = time.time()
    dt = time.time() - SUBMIT_STAGE["t0"]
    print(f"[lepao-webapp] submit 阶段 {name} 累计 {dt:.1f}s", flush=True)


def save_session(sess):
    if sess is None:
        try:
            os.remove(SESSION_FILE)
        except OSError:
            pass
        return
    data = {
        "host": sess.host, "school_id": sess.school_id, "uid": sess.uid,
        "token": sess.token, "student_num": sess.student_num,
        "term_id": sess.term_id, "school_name": sess.school_name,
        "refresh_token": getattr(sess, "refresh_token", ""),
    }
    with open(SESSION_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


def _is_local_proxy(server):
    """ProxyServer 是否指向「本工程的抓包端口」（8081/8086/8090）。

    只认这三个端口，是为了不误伤用户自己的 Clash / v2ray（常见 7890、1080、10808）。
    """
    s = (server or "").strip()
    if not s:
        return False
    s = s.replace("http://", "").replace("https://", "")
    host, _, port_s = s.rpartition(":")
    if not port_s:
        host, port_s = s, ""
    host = host.strip("[] ").lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        return False
    try:
        return int(port_s) in CAPTURE_PORTS
    except ValueError:
        return False


def fix_stuck_proxy(verbose=True):
    """启动自检：只清理「本工程抓包留下的」代理残留，不碰用户自己的代理。

    处理顺序：
      1) 有 _private/proxy_backup.json → 按备份原样还原（用户原来的 Clash 等原封不动）
      2) ProxyEnable=1 且指向本机抓包端口 → 关掉
      3) AutoConfigURL 指向本机 /proxy.pac → 删除

    为什么要这么谨慎：老版本启动时直接写 ProxyEnable=0，会把用户的 Clash / 公司代理
    一起关掉，表现就是「开个脚本，别的网页都打不开了」。
    """
    changed = []
    bak = _load_backup()
    if bak is not None:
        try:
            _restore_proxy(bak)
            _clear_backup()
            changed.append(f"按备份还原（enable={bak.get('enable')} "
                           f"server={bak.get('server') or '-'}）")
        except Exception as e:  # noqa: BLE001
            if verbose:
                print(f"[lepao-webapp] 按备份还原代理失败：{e}")

    try:
        cur = _read_proxy()
    except Exception:
        cur = None

    if cur:
        if cur.get("enable") and _is_local_proxy(cur.get("server")):
            try:
                _write_proxy(0, override=str(cur.get("override") or ""),
                             pac=str(cur.get("pac") or ""))
                changed.append(f"关闭残留抓包代理 {cur.get('server')}")
            except Exception as e:  # noqa: BLE001
                if verbose:
                    print(f"[lepao-webapp] 检测到残留代理 {cur.get('server')}，但关闭失败：{e}")
                    print("[lepao-webapp] 请手动运行 启动脚本\\4-关闭系统代理-救急.bat")
        pac = str(cur.get("pac") or "").strip().lower()
        if pac and pac.endswith("/proxy.pac") and ("127.0.0.1" in pac or "localhost" in pac):
            try:
                _write_proxy(int(cur.get("enable") or 0), pac="")
                changed.append(f"删除残留 PAC {pac}")
            except Exception:
                pass
    if verbose and changed:
        print("[lepao-webapp] 已清理残留：" + "；".join(changed))
        print("[lepao-webapp] 启动网页不需要任何代理，网络已恢复正常")
    return changed


def load_session():
    if not os.path.isfile(SESSION_FILE):
        return None
    try:
        with open(SESSION_FILE, encoding="utf-8") as f:
            d = json.load(f)
        s = Session(host=d.get("host", "api3.lptiyu.com"), school_id=d.get("school_id", 816),
                    uid=d.get("uid", ""), token=d.get("token", ""),
                    student_num=d.get("student_num", ""))
        s.term_id = int(d.get("term_id") or 0)
        s.school_name = d.get("school_name") or ""
        s.refresh_token = d.get("refresh_token") or ""
        return s
    except Exception:
        return None


# ---------------------------------------------------------------- 一键抓凭证
# 复刻 capture_launcher 的安全顺序：先起 MITM 确认监听，才设代理；任何退出路径都恢复原值。
MITM = os.path.join(REPO, "工具", "mitm_debug_proxy.py")
CAP = {"proc": None, "orig": None, "started": 0.0, "running": False,
       "baseline": 0, "port": 8086, "mode": "pac", "msg": "", "pending": None}
CAP_LOCK = threading.Lock()


PS_KEY = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings"
PROXY_BACKUP = os.path.join(DATA_DIR, "proxy_backup.json")

# ---- 只把这些域名导进抓包代理（PAC 模式）。其余一律 DIRECT。
# 这是「开了脚本也不再整机断网」的根本保证：其它网页根本没经过 MITM。
PAC_HOSTS = ("lptiyu.com", "weixin.qq.com", "wx.qq.com", "servicewechat.com")
CAPTURE_PORTS = (8081, 8086, 8090)   # 本工程用过的抓包端口（清残留时只认这几个）
# 全局模式也要排除本机 / 局域网，否则控制台 http://127.0.0.1:8780 自己都会被代理。
PROXY_OVERRIDE = "<local>;127.*;localhost;*.local;10.*;172.16.*;192.168.*"
SERVER_PORT = {"port": 8780}


def _reg(*args):
    """调 reg.exe。winreg 直连常被安全软件拦成 WinError 5，走子进程更稳。"""
    r = subprocess.run(["reg", *args], capture_output=True, text=True, timeout=15)
    if r.returncode != 0:
        raise RuntimeError(((r.stdout or "") + (r.stderr or "")).strip()
                           or f"reg 返回 {r.returncode}")
    return r


def _refresh_wininet():
    """通知 WinINET 重新读设置，否则已经开着的浏览器/微信用的是旧代理值。"""
    try:
        import ctypes
        w = ctypes.windll.wininet
        w.InternetSetOptionW(0, 39, 0, 0)   # SETTINGS_CHANGED
        w.InternetSetOptionW(0, 37, 0, 0)   # REFRESH
    except Exception:
        pass


def _read_proxy():
    """读代理设置（ProxyEnable / ProxyServer / ProxyOverride / AutoConfigURL）。

    用 split(None, 2) 而不是按「4 个空格」切：ProxyServer 值里含空格时也能读全。
    """
    out = {"enable": 0, "server": "", "override": "", "pac": ""}
    got = False
    try:
        r = subprocess.run(["reg", "query", PS_KEY], capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and (r.stdout or "").strip():
            got = True
            for line in (r.stdout or "").splitlines():
                parts = line.split(None, 2)
                if len(parts) < 3:
                    continue
                name, kind, val = parts[0].strip(), parts[1].strip(), parts[2].strip()
                if name == "ProxyEnable":
                    try:
                        out["enable"] = int(val, 16) if kind == "REG_DWORD" else int(val)
                    except ValueError:
                        out["enable"] = 0
                elif name == "ProxyServer":
                    out["server"] = val
                elif name == "ProxyOverride":
                    out["override"] = val
                elif name == "AutoConfigURL":
                    out["pac"] = val
    except Exception:
        got = False
    if got:
        return out
    # 回退：安全软件把 reg.exe 拦了就直接读注册表（读权限一般不受限）
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as k:
            def _g(name, dflt=""):
                try:
                    return winreg.QueryValueEx(k, name)[0]
                except OSError:
                    return dflt
            out["enable"] = int(_g("ProxyEnable", 0) or 0)
            out["server"] = str(_g("ProxyServer", "") or "")
            out["override"] = str(_g("ProxyOverride", "") or "")
            out["pac"] = str(_g("AutoConfigURL", "") or "")
    except Exception:
        pass
    return out


def _write_proxy(enable, server=None, override=None, pac=None):
    """写代理设置。

    pac=None  → 不动 AutoConfigURL
    pac=""    → 删除 AutoConfigURL（关掉 PAC）
    pac=url   → 写入 PAC 地址
    """
    _reg("add", PS_KEY, "/v", "ProxyEnable", "/t", "REG_DWORD", "/d", str(int(enable)), "/f")
    if server is not None:
        _reg("add", PS_KEY, "/v", "ProxyServer", "/t", "REG_SZ", "/d", server, "/f")
    if override is not None:
        _reg("add", PS_KEY, "/v", "ProxyOverride", "/t", "REG_SZ", "/d", override, "/f")
    if pac is not None:
        if pac:
            _reg("add", PS_KEY, "/v", "AutoConfigURL", "/t", "REG_SZ", "/d", pac, "/f")
        else:
            subprocess.run(["reg", "delete", PS_KEY, "/v", "AutoConfigURL", "/f"],
                           capture_output=True, text=True, timeout=10)
    _refresh_wininet()


# ---------------------------------------------------------------- 备份 / 恢复
def _save_backup(d):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(PROXY_BACKUP, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
    except OSError:
        pass


def _load_backup():
    try:
        with open(PROXY_BACKUP, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def _clear_backup():
    try:
        os.remove(PROXY_BACKUP)
    except OSError:
        pass


def _restore_proxy(d):
    """把系统代理恢复成备份里的原值；d 为空则关代理 + 清 PAC。"""
    if not isinstance(d, dict):
        _write_proxy(0, "", "", "")
        return
    _write_proxy(int(d.get("enable") or 0),
                 str(d.get("server") or ""),
                 str(d.get("override") or ""),
                 str(d.get("pac") or ""))


def _pac_text(port):
    """只把 PAC_HOSTS 的域名导到本机代理，其余 DIRECT。

    末尾的 `; DIRECT` 是兜底：MITM 挂了也只是抓不到包，网页照常打开。
    """
    hosts = ", ".join('"%s"' % h for h in PAC_HOSTS)
    lines = [
        "function FindProxyForURL(url, host) {",
        f"  var d = [{hosts}];",
        "  host = (host || '').toLowerCase();",
        "  for (var i = 0; i < d.length; i++) {",
        "    var x = d[i];",
        "    if (host === x || host.slice(-(x.length + 1)) === '.' + x)",
        f"      return 'PROXY 127.0.0.1:{port}; DIRECT';",
        "  }",
        "  return 'DIRECT';",
        "}",
        "",
    ]
    return "\n".join(lines)


def _port_open(port, timeout=0.4):
    import socket as _s
    try:
        c = _s.create_connection(("127.0.0.1", port), timeout=timeout)
        c.close()
        return True
    except Exception:
        return False


def _log_lines():
    path = os.path.join(DATA_DIR, "capture_log.jsonl")
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [ln for ln in f if ln.strip()]


def capture_start(port=8086, skip_proxy=False, mode="pac"):
    """起抓包。

    mode="pac"（默认）只把 PAC_HOSTS 里的域名导到本机代理，其他网站直连；
    mode="global"   系统全局代理（兼容不认 PAC 的客户端），但排除本机 / 局域网。

    不管哪种模式：先起 MITM 并确认监听，才动代理；任何退出路径都按备份还原。
    """
    with CAP_LOCK:
        if CAP["running"]:
            return {"ok": False, "error": "已经在抓取中"}
        if _port_open(port):
            return {"ok": False, "error": f"端口 {port} 被占用，先关掉之前的抓包窗口"}

        CAP["orig"] = _read_proxy()
        CAP["baseline"] = len(_log_lines())
        CAP["port"] = port
        CAP["mode"] = mode if mode in ("pac", "global") else "pac"
        CAP["msg"] = ""
        CAP["pending"] = None
        # 先落一份备份：MITM 被强杀时由它自己的 atexit 兜底还原
        _save_backup(CAP["orig"])
        env = dict(os.environ)
        # 用 msys2 的 openssl 给每个域名现签叶证书；装在其他路径也不影响（PATH 只是前缀）
        env["PATH"] = (r"D:\msys2\mingw64\bin;D:\msys2\usr\bin;"
                       + env.get("PATH", ""))
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            proc = subprocess.Popen([sys.executable, "-u", MITM, "--port", str(port)],
                                    cwd=REPO, env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            _clear_backup()
            CAP["orig"] = None
            return {"ok": False, "error": f"MITM 启动失败：{e}"}

        # 先确认监听，才动系统代理
        ok = False
        for _ in range(100):
            if _port_open(port):
                ok = True
                break
            if proc.poll() is not None:
                break
            time.sleep(0.15)
        if not ok:
            try:
                proc.kill()
            except Exception:
                pass
            _clear_backup()
            CAP["orig"] = None
            return {"ok": False, "error": "MITM 没起来，代理设置一个字都没动（网络不受影响）"}

        if not skip_proxy:
            try:
                if CAP["mode"] == "pac":
                    # 只代理乐跑域名；ProxyEnable=0 所以其他网站完全直连，不会被拖死。
                    _write_proxy(0, override=PROXY_OVERRIDE,
                                 pac=f"http://127.0.0.1:{SERVER_PORT['port']}/proxy.pac")
                else:
                    # 全局模式必须清 PAC，否则 PAC 优先，全局代理根本不生效
                    _write_proxy(1, f"127.0.0.1:{port}", PROXY_OVERRIDE, pac="")
            except Exception as e:  # noqa: BLE001 - 权限不足时给手动兜底
                try:
                    proc.kill()
                except Exception:
                    pass
                _clear_backup()
                CAP["orig"] = None
                return {"ok": False, "need_manual": True,
                        "error": f"自动改系统代理失败（{e}）。",
                        "hint": f"手动把 Windows 代理设为 127.0.0.1:{port}，然后点「我已设好代理」。"}
        CAP.update(proc=proc, running=True, started=time.time(),
                   msg=("MITM 已就绪（只代理乐跑域名），请打开小程序"
                        if CAP["mode"] == "pac" else
                        "MITM 已就绪（全局代理），请打开小程序"))
        threading.Thread(target=_capture_watch, daemon=True).start()
        threading.Thread(target=_capture_guard, daemon=True).start()
        return {"ok": True, "port": port, "mode": CAP["mode"]}


def capture_stop(reason=""):
    """停抓包并把系统代理还原。任何路径（手动停 / 超时 / 进程崩 / 看门狗）都走这里。"""
    with CAP_LOCK:
        if not CAP["running"] and CAP["proc"] is None and CAP["orig"] is None:
            return
        CAP["running"] = False
        err = ""
        if CAP["orig"] is not None:
            try:
                _restore_proxy(CAP["orig"])
            except Exception as e:  # noqa: BLE001
                err = f"代理恢复失败（{e}），请双击 启动脚本\\4-关闭系统代理-救急.bat"
            CAP["orig"] = None
        _clear_backup()
        p = CAP["proc"]
        CAP["proc"] = None
        if p and p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=5)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
        if err:
            CAP["msg"] = err
        elif reason:
            CAP["msg"] = reason


def _capture_guard():
    """看门狗：抓包进程一死 / 端口连续不通，立刻还原系统代理。

    这是「开着脚本整机断网」的最后一层保险：只要 MITM 不在了，
    3 秒内代理就回到原样，浏览器和微信马上能上网。
    """
    miss = 0
    while True:
        time.sleep(1.2)
        if not CAP["running"]:
            return
        p = CAP.get("proc")
        if p is None:
            return
        dead = p.poll() is not None
        if not dead:
            if _port_open(CAP["port"]):
                miss = 0
                continue
            miss += 1
            dead = miss >= 3
        if dead:
            capture_stop("抓包进程已退出，系统代理已自动还原（网络正常，可重新点一次）")
            return


def _capture_watch():
    """轮询抓包日志，一出现带 token 的 v3 明文就收工；**先恢复代理再验证**。"""
    deadline = time.time() + 240
    cand = None
    while CAP["running"] and time.time() < deadline:
        time.sleep(1.0)
        lines = _log_lines()
        if len(lines) <= CAP["baseline"]:
            continue
        for ln in lines[CAP["baseline"]:]:
            try:
                rec = json.loads(ln)
            except Exception:
                continue
            pl = rec.get("plain") or {}
            c = _extract_cred(pl)
            if not c:
                continue
            # 只记候选，取最后一条（最新的登录状态）
            cand = {"host": rec.get("host") or "api3.lptiyu.com",
                    "school_id": c["school_id"], "uid": c["uid"], "token": c["token"],
                    "refresh_token": c["refresh_token"],
                    "refresh_expire": c["refresh_expire"],
                    "student_num": c["student_num"]}
        CAP["baseline"] = len(lines)
        if cand:
            break

    capture_stop("已抓到凭证")          # 先恢复代理、杀掉 MITM
    if not cand:
        # 若看门狗已经写了「进程已退出」之类的原因，就别覆盖成「超时」
        if not CAP["msg"]:
            CAP["msg"] = "超时未抓到凭证，已恢复代理"
        return
    time.sleep(0.6)                      # 等代理设置真正生效
    sess = Session(host=cand["host"], school_id=cand["school_id"], uid=cand["uid"],
                   token=cand["token"], student_num=cand["student_num"])
    sess.refresh_token = cand.get("refresh_token") or ""
    try:
        sess.get_terms()
        sess.profile()
    except V3Error as e:
        CAP["msg"] = f"抓到了凭证但验证失败：{e}"
        return
    # 验证通过：不直接登录，把凭证交给前端填进登录框（用户自己点「登录」）
    CAP["pending"] = cand
    CAP["msg"] = "凭证已获取，已填入登录框"


def _extract_cred(pl):
    """从 v3 明文里取凭证。loginByCode 的 token 在 token_data 里，不是顶层 token。

    返回 dict(token, uid, refresh_token, refresh_expire, student_num, school_id) 或 None。
    """
    if not isinstance(pl, dict):
        return None
    pools = [pl]
    for k in ("token_data", "data", "user", "auth_data"):
        v = pl.get(k)
        if isinstance(v, dict):
            pools.append(v)
    tok = uid = rt = ""
    exp = 0
    for p in pools:
        tok = tok or str(p.get("token") or p.get("access_token") or "")
        uid = uid or str(p.get("uid") or p.get("user_id") or "")
        rt = rt or str(p.get("refresh_token") or "")
        try:
            exp = exp or int(p.get("refresh_expire") or 0)
        except (TypeError, ValueError):
            pass
    if not tok or not uid:
        return None
    return {"token": tok, "uid": uid, "refresh_token": rt, "refresh_expire": exp,
            "student_num": str(pl.get("student_num") or ""),
            "school_id": pl.get("school_id") or 0}


def _net_verdict(rows):
    """把自检结果翻译成一句人话结论。"""
    base, api, oss = rows[-1], rows[0], rows[1]
    if not base["ok"]:
        return ("连外网基线都不通：校园网大概率没认证（Portal 掉线）或出口被封。"
                "先在浏览器打开任意网站，看是否被跳到认证页")
    if not api["ok"]:
        return "乐跑 API 不通：校内 DNS 或出口策略问题。换手机热点再自检一次做对比"
    if not oss["ok"]:
        return ("API 通、OSS 不通 —— 这就是提交卡住的典型原因（轨迹文件要上传到阿里云 OSS）。"
                "换手机热点，或避开 20:00-23:00 高峰")
    if (oss.get("tcp_s") or 0) > 2.0:
        return "三项都通，但 OSS 建连偏慢（>2s）：晚间高峰仍可能超时，建议避开高峰提交"
    return ("网络侧没问题：三项都通、建连正常。若仍提交失败，重点查 token 是否被顶号、"
            "以及系统时间是否准确")


def last_capture():
    """从抓包日志里翻出最近一条带 token 的 v3 明文，供登录页自动预填。"""
    path = os.path.join(DATA_DIR, "capture_log.jsonl")
    if not os.path.isfile(path):
        return None
    best = None
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                c = _extract_cred(rec.get("plain") or {})
                if not c:
                    continue
                best = {
                    "host": rec.get("host") or "api3.lptiyu.com",
                    "school_id": c["school_id"],
                    "uid": c["uid"],
                    "token": c["token"],
                    "refresh_token": c["refresh_token"],
                    "refresh_expire": c["refresh_expire"],
                    "student_num": c["student_num"],
                    "at": rec.get("t") or "",
                }
    except OSError:
        return None
    return best


def today_count(sess):
    """今天已经提交过几条（含无效）。翻页统计——服务端每页固定 10 条，只数第一页会漏。"""
    today = datetime.date.today()
    n = 0
    for page in range(1, 7):
        try:
            data = sess.records(page=page, limit=10)
        except V3Error:
            break
        lst = data.get("list") if isinstance(data, dict) else data
        if not lst:
            break
        for r in lst:
            ts = r.get("start_time") or r.get("time") or r.get("run_time")
            try:
                ts = int(float(ts))
            except (TypeError, ValueError):
                continue
            try:
                if datetime.datetime.fromtimestamp(ts).date() == today:
                    n += 1
            except (OSError, ValueError):
                continue
        if len(lst) < 10:
            break
    return n


# ---------------------------------------------------------------- 轨迹合成
def haversine_m(lat1, lng1, lat2, lng2):
    import math
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _stadium_loop(points, perimeter_m=420.0):
    """生成一条**经过所有打卡点、形状像操场跑道**的闭合路径。

    几何（体育场 / stadium）：

        直道A（经过打卡点）：P1 ────────── P2        y = 0
        弯道1：以 (d, W/2) 为圆心、W/2 为半径的半圆，从 (d,0) 绕到 (d,W)
        直道B（平行）：        x 从 d 回到 0            y = W
        弯道2：以 (0, W/2) 为圆心、W/2 为半径的半圆，从 (0,W) 绕回 (0,0)

    周长 = 2d + πW  →  W = max((目标周长 - 2d)/π, 25)

    这样：
      · P1、P2 直接落在直道A上（距离 0，不是"旁边几十米"）
      · 形状是标准两条直道 + 两个半圆弯道，和真实操场一致
      · 宽度 W 由目标周长反推，跑道宽窄自适应

    单点：以该点为圆心画圆（半径 ≤30 m）。
    3 个以上打卡点：退化为"外扩多边形"（每个点都是路径顶点）。

    返回 (loop, acc, per)。
    """
    import math
    if not points:
        raise ValueError("没有打卡点")

    n = len(points)
    clat = sum(p["lat"] for p in points) / n
    clng = sum(p["lng"] for p in points) / n
    Bt = 6371000.0 * math.pi / 180.0
    Vt = Bt * math.cos(math.radians(clat))

    def to_acc(loop):
        acc = [0.0]
        for i in range(1, len(loop)):
            acc.append(acc[-1] + haversine_m(loop[i - 1][0], loop[i - 1][1],
                                             loop[i][0], loop[i][1]))
        return acc

    # ---------- 单点：圆 ----------
    if n == 1:
        r = min(max(perimeter_m / (2.0 * math.pi), 18.0), 30.0)
        loop = []
        steps = 160
        for k in range(steps):
            ang = 2.0 * math.pi * k / steps
            loop.append((clat + (r * math.sin(ang)) / Bt,
                         clng + (r * math.cos(ang)) / Vt))
        loop.append(loop[0])
        acc = to_acc(loop)
        return loop, acc, acc[-1]

    # ---------- 两个点：体育场（直道经过两点） ----------
    if n == 2:
        p1, p2 = points[0], points[-1]
        d = haversine_m(p1["lat"], p1["lng"], p2["lat"], p2["lng"])
        if d < 8.0:                      # 两点几乎重合 → 当作单点处理
            return _stadium_loop([p1], perimeter_m)

        Ht = (p2["lng"] - p1["lng"]) * Vt
        Ut = (p2["lat"] - p1["lat"]) * Bt
        Wl = math.hypot(Ht, Ut) or 1.0
        ux, uy = Ht / Wl, Ut / Wl        # 直道方向（P1→P2）
        vx, vy = -uy, ux                 # 垂直方向（指向跑道另一侧）

        # 跑道宽度 W：周长 = 2d + πW
        Wr = max((perimeter_m - 2.0 * d) / math.pi, 25.0)

        def ll(x, y):
            """局部坐标 (沿直道 x, 垂直 y) → 经纬度，原点在 P1。"""
            lat = p1["lat"] + (uy * x + vy * y) / Bt
            lng = p1["lng"] + (ux * x + vx * y) / Vt
            return (lat, lng)

        loop = []
        # 直道A：P1 → P2（y=0，必经两点）
        steps_a = max(int(d / 5.0), 8)
        for k in range(steps_a + 1):
            loop.append(ll(k / steps_a * d, 0.0))
        # 弯道1：圆心 (d, W/2)，半圆从 (d,0) 到 (d,W)
        steps_b = 40
        for k in range(1, steps_b + 1):
            ang = math.pi * k / steps_b
            loop.append(ll(d + (Wr / 2.0) * math.sin(ang),
                           (Wr / 2.0) * (1.0 - math.cos(ang))))
        # 直道B：P2 → P1（y=W）
        for k in range(steps_a + 1):
            loop.append(ll(d - k / steps_a * d, Wr))
        # 弯道2：圆心 (0, W/2)，半圆从 (0,W) 回到 (0,0)
        for k in range(1, steps_b):
            ang = math.pi * k / steps_b
            loop.append(ll(-(Wr / 2.0) * math.sin(ang),
                           (Wr / 2.0) * (1.0 + math.cos(ang))))
        loop.append(loop[0])
        acc = to_acc(loop)
        return loop, acc, acc[-1]

    # ---------- 3 个以上：PCA 包络椭圆（把所有点都包进来） ----------
    # 原实现只用「最远两点」定长短轴，其余点可能落在椭圆外。
    # 现在用主成分分析定方向，再把长短轴放大到能包住所有点（留 4% 余量），
    # 最后按目标周长等比放大 —— 椭圆至少覆盖每个打卡点，不会有「椭圆外的点」。
    mx = sum(p['lng'] for p in points) / n
    my = sum(p['lat'] for p in points) / n
    xs, ys = [], []
    for p in points:
        dx = (p['lng'] - mx) * Vt
        dy = (p['lat'] - my) * Bt
        xs.append(dx)
        ys.append(dy)
    # 协方差主轴
    sxx = sum(x * x for x in xs) / n
    syy = sum(y * y for y in ys) / n
    sxy = sum(xs[i] * ys[i] for i in range(n)) / n
    if abs(sxy) < 1e-9 and abs(sxx - syy) < 1e-9:
        theta = 0.0
    else:
        theta = 0.5 * math.atan2(2.0 * sxy, sxx - syy)
    ct, st = math.cos(theta), math.sin(theta)
    # 投影到主轴坐标
    px = [xs[i] * ct + ys[i] * st for i in range(n)]
    py = [-xs[i] * st + ys[i] * ct for i in range(n)]
    # 椭圆略小于点的分布（0.88 倍），让打卡点落在椭圆外侧，
    # 再用局部外凸把轨迹推到点上 —— 这样凸起是向外的，形状才是「椭圆 + 小鼓包」
    a0 = max(max(abs(v) for v in px) * 0.88, 12.0)
    b0 = max(max(abs(v) for v in py) * 0.88, 22.0)
    # 不做任何放大：椭圆严格贴合打卡点分布（0.88 倍），周长小就跑多几圈。
    # 一旦放大，打卡点会全部落进椭圆内部，外凸逻辑就失效了。

    # 主轴方向（米制单位向量）
    ux, uy = ct, st

    # 纯椭圆（不做任何凸起/缩放）。离椭圆太远的打卡点，交给 build_run 去支线。
    loop = []
    steps = 480
    for k2 in range(steps):
        ang = 2.0 * math.pi * k2 / steps
        ex = a0 * math.cos(ang)
        ey = b0 * math.sin(ang)
        dx = ex * ux - ey * uy
        dy = ex * uy + ey * ux
        loop.append((my + dy / Bt, mx + dx / Vt))
    loop.append(loop[0])
    acc = to_acc(loop)
    return loop, acc, acc[-1]


def _nearest_on_path(path, lat, lng):
    """返回 (最近距离米, 最近点索引)。"""
    best_d, best_i = 1e18, 0
    for i, (la, ln) in enumerate(path):
        d = haversine_m(lat, lng, la, ln)
        if d < best_d:
            best_d, best_i = d, i
    return best_d, best_i


def _build_detours(loop, points, threshold_m=12.0):
    """对离主轨迹太远的打卡点，构造「出去—经过点—回来」的支线段。

    支线只走一次（放在轨迹开头），主椭圆完全不变。
    往返用一点横向偏移，避免完全重叠成一条线。
    """
    segs = []
    for pt in points:
        d, idx = _nearest_on_path(loop, pt["lat"], pt["lng"])
        if d <= threshold_m:
            continue
        a_lat, a_lng = loop[idx]
        # 往返回路各偏 3 米，形成细长的「舌头」而不是重叠直线
        mid_lat = (a_lat + pt["lat"]) / 2.0
        mid_lng = (a_lng + pt["lng"]) / 2.0
        dlat = pt["lat"] - a_lat
        dlng = pt["lng"] - a_lng
        # 垂直方向偏移
        ox = -dlng * 0.00003
        oy = dlat * 0.00003
        segs.append([
            (a_lat, a_lng),
            (mid_lat + oy, mid_lng + ox),
            (pt["lat"], pt["lng"]),
            (mid_lat - oy, mid_lng - ox),
            (a_lat, a_lng),
        ])
    return segs


def build_run(points, target_km, pace, seed=None):
    """生成一条"像真人跑"的轨迹。

    结构：
      前段（只走一次）—— 对每个离主轨迹太远的打卡点，支一条线出去经过它再回来
      后段 —— 纯椭圆，循环 N 圈

    速度由 realism.speed_curve 给出（含热身/冷却/±6% 抖动/偶发停顿），
    按时间采样（1 Hz）沿路径推进。
    """
    import bisect
    import math as _m
    import random as _rnd
    from lepao import realism

    rnd = _rnd.Random(seed)
    target_m = float(target_km) * 1000.0
    perimeter = min(800.0, max(300.0, target_m / 5.0))
    loop, acc, per = _stadium_loop(points, perimeter_m=perimeter)

    # ---- 支线：拼成一条独立的路径，只走一次 ----
    segs = _build_detours(loop, points)
    detour = []
    for seg in segs:
        detour.extend(seg)
    detour_acc = [0.0]
    for i in range(1, len(detour)):
        detour_acc.append(detour_acc[-1] + haversine_m(
            detour[i - 1][0], detour[i - 1][1], detour[i][0], detour[i][1]))
    detour_len = detour_acc[-1] if detour else 0.0

    base_v = 1000.0 / float(pace)
    total_s = max(int(target_m / base_v), 30)
    speeds = realism.speed_curve(base_v, total_s, rnd)

    noise_m = float(realism.REALISM["gps_noise_m"])
    drift_m = float(realism.REALISM["lap_drift_m"])

    nz = [0.0, 0.0]
    pts = []
    cum = 0.0
    for t, v in enumerate(speeds):
        cum += v
        if detour_len and cum <= detour_len:
            # 前段：沿支线走
            s0 = cum
            i = bisect.bisect_right(detour_acc, s0) - 1
            i = max(0, min(i, len(detour) - 2))
            seg = detour_acc[i + 1] - detour_acc[i]
            f = (s0 - detour_acc[i]) / seg if seg > 0 else 0.0
            lat = detour[i][0] + (detour[i + 1][0] - detour[i][0]) * f
            lng = detour[i][1] + (detour[i + 1][1] - detour[i][1]) * f
            lap = 0
        else:
            # 后段：循环纯椭圆
            s0 = (cum - detour_len) % per
            lap = int((cum - detour_len) // per)
            i = bisect.bisect_right(acc, s0) - 1
            i = max(0, min(i, len(loop) - 2))
            seg = acc[i + 1] - acc[i]
            f = (s0 - acc[i]) / seg if seg > 0 else 0.0
            lat = loop[i][0] + (loop[i + 1][0] - loop[i][0]) * f
            lng = loop[i][1] + (loop[i + 1][1] - loop[i][1]) * f
            if drift_m:
                off = drift_m * (((lap % 3) - 1) / 1.5)
                lat += off / 111320.0
        # GPS 噪声：一阶自回归
        nz[0] = 0.75 * nz[0] + 0.25 * rnd.uniform(-noise_m, noise_m)
        nz[1] = 0.75 * nz[1] + 0.25 * rnd.uniform(-noise_m, noise_m)
        lat += nz[0] / 111320.0
        lng += nz[1] / (111320.0 * _m.cos(_m.radians(lat)))
        pts.append({"a": round(lat, 6), "o": round(lng, 6), "t": t})
        if cum >= target_m + detour_len:
            break

    real_m = 0.0
    for i in range(1, len(pts)):
        real_m += haversine_m(pts[i - 1]["a"], pts[i - 1]["o"],
                              pts[i]["a"], pts[i]["o"])
    return pts, real_m / 1000.0, len(pts), speeds


def build_loop(points, target_m, step_m=8.0, seed=None):
    """兼容旧调用：只要坐标序列。"""
    pts, _km, _used, _sp = build_run(points, target_m / 1000.0, 310, seed)
    return [(p["a"], p["o"]) for p in pts]


def make_track(preview):
    """兼容旧调用：给了 coords 就按配速补时间轴（新代码请直接用 build_run）。"""
    coords = preview["coords"]
    pace = preview["pace"]
    dist_m = 0.0
    pts = []
    t = 0.0
    for i, (lat, lng) in enumerate(coords):
        if i:
            pl, pg = coords[i - 1]
            d = haversine_m(pl, pg, lat, lng)
            dist_m += d
            t += d / 1000.0 * pace
        pts.append({"a": lat, "o": lng, "t": int(t)})
    return pts, dist_m / 1000.0, int(t)


def cover_points(coords, points, radius_m):
    hit = []
    for p in points:
        for (lat, lng) in coords:
            if haversine_m(p["lat"], p["lng"], lat, lng) <= radius_m:
                hit.append(p)
                break
    return hit


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "lepao-webapp"
    protocol_version = "HTTP/1.1"

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def log_message(self, fmt, *args):
        pass

    # ---------------------------------------------------------- GET
    def _fail(self, e):
        """任何未捕获异常都变成一个可读 JSON —— 绝不再「静默断连」。

        老行为：异常冒到 BaseHTTPRequestHandler → 关连接 → 浏览器拿到
        net::ERR_EMPTY_RESPONSE → 页面永远停在「提交中…」。
        """
        stage = SUBMIT_STAGE.get("s") or ""
        dt = (time.time() - SUBMIT_STAGE["t0"]) if SUBMIT_STAGE.get("t0") else 0.0
        print(f"[lepao-webapp] 请求异常 stage={stage or '-'} {dt:.1f}s: "
              f"{type(e).__name__}: {e}", flush=True)
        try:
            self._send(200, {
                "ok": False,
                "error": f"{type(e).__name__}: {e}",
                "stage": stage,
                "elapsed": round(dt, 1),
                "hint": "后端在这一步抛异常；重试前先看控制台窗口的 traceback",
            })
        except Exception:
            pass

    def do_GET(self):
        SUBMIT_STAGE["s"] = ""
        try:
            self._get()
        except Exception as e:  # noqa: BLE001
            self._fail(e)

    def _get(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            try:
                with open(INDEX, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except OSError as e:
                self._send(500, f"index.html 缺失: {e}", "text/plain; charset=utf-8")
            return
        if path == "/proxy.pac":
            # PAC：只把乐跑域名导到本机抓包端口，其他网站一律 DIRECT。
            body = _pac_text(CAP["port"] if CAP["running"] else 8086)
            self._send(200, body, "application/x-ns-proxy-autoconfig; charset=utf-8")
            return
        if path == "/auto":
            # 绕过前端：用最近抓到的凭证直接登录，然后跳回主页
            cand = CAP.get("pending") or last_capture()
            if not cand:
                self._send(200, "还没抓到凭证。先点「一键获取凭证」。", "text/plain; charset=utf-8")
                return
            sess = Session(host=cand.get("host") or "api3.lptiyu.com",
                           school_id=cand.get("school_id") or 816,
                           uid=str(cand.get("uid") or ""),
                           token=cand.get("token") or "",
                           student_num=str(cand.get("student_num") or ""))
            try:
                sess.get_terms()
                sess.profile()
            except V3Error as e:
                self._send(200, f"用最近凭证登录失败：{e}\n\n请重新点「一键获取凭证」。",
                           "text/plain; charset=utf-8")
                return
            S["sess"] = sess
            save_session(sess)
            self.send_response(302)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/api/me":
            sess = S["sess"]
            if not sess:
                self._send(401, {"ok": False, "error": "未登录"})
                return
            try:
                prof = sess.profile()
                prof["today_count"] = today_count(sess)
            except V3Error as e:
                self._send(200, {"ok": False, "error": str(e), "need_login": e.status == 101})
                return
            self._send(200, {"ok": True, "profile": prof})
            return
        if path == "/api/last-capture":
            self._send(200, {"ok": True, "capture": last_capture()})
            return
        if path == "/api/netcheck":
            # 提交前自检：把「校园网到底卡在哪」变成可读结果
            sess = S["sess"]
            api_host = (getattr(sess, "host", "") or "api3.lptiyu.com").strip()
            targets = [(api_host, 443, "乐跑 API"),
                       ("lptiyu-data.oss-cn-hangzhou.aliyuncs.com", 443, "OSS 轨迹上传"),
                       ("www.baidu.com", 443, "外网基线")]
            rows = []
            for h, port, why in targets:
                t0 = time.time()
                ok, _dns, tcp_s, msg = tcp_probe(h, port)
                rows.append({"host": h, "port": port, "why": why, "ok": ok,
                             "tcp_s": (round(tcp_s, 2) if tcp_s is not None else None),
                             "msg": msg, "ms": round((time.time() - t0) * 1000)})
            self._send(200, {"ok": True, "rows": rows, "verdict": _net_verdict(rows)})
            return
        if path == "/api/records":
            sess = S["sess"]
            if not sess:
                self._send(401, {"ok": False, "error": "未登录"})
                return
            try:
                data = sess.records()
            except V3Error as e:
                self._send(200, {"ok": False, "error": str(e)})
                return
            self._send(200, {"ok": True, "records": data})
            return
        self._send(404, {"ok": False, "error": "not found"})

    # ---------------------------------------------------------- POST
    def do_POST(self):
        SUBMIT_STAGE["s"] = ""
        SUBMIT_STAGE["t0"] = 0.0
        try:
            self._post()
        except Exception as e:  # noqa: BLE001
            self._fail(e)

    def _post(self):
        path = self.path.split("?", 1)[0]
        data = self._body()

        if path == "/api/login":
            token = (data.get("token") or "").strip()
            uid = str(data.get("uid") or "").strip()
            school = data.get("school_id") or 0
            host = (data.get("host") or "api3.lptiyu.com").strip()
            stu = (data.get("student_num") or "").strip()
            if not token or not uid:
                self._send(400, {"ok": False, "error": "token 和 uid 都要填"})
                return
            sess = Session(host=host, school_id=school or 0, uid=uid, token=token,
                           student_num=stu, card_id=stu)
            sess.refresh_token = (data.get("refresh_token") or "").strip()
            try:
                sess.get_terms()
                prof = sess.profile()
                prof["today_count"] = today_count(sess)
            except V3Error as e:
                self._send(401, {"ok": False, "error": str(e)})
                return
            S["sess"] = sess
            save_session(sess)
            self._send(200, {"ok": True, "profile": prof,
                             "refresh_saved": bool(sess.refresh_token)})
            return

        if path == "/api/refresh":
            sess = S["sess"]
            if not sess:
                self._send(401, {"ok": False, "error": "未登录"})
                return
            rt = (data.get("refresh_token") or "").strip() or getattr(
                sess, "refresh_token", "")
            if not rt:
                self._send(400, {"ok": False,
                                 "error": "无 refresh_token：请在抓号后填入，或重新 capture 一次"})
                return
            try:
                at, new_rt, exp = sess.refresh(rt)
                sess.refresh_token = new_rt
                sess.get_terms()
                prof = sess.profile()
                prof["today_count"] = today_count(sess)
            except V3Error as e:
                self._send(200, {"ok": False, "error": str(e), "need_recapture": True})
                return
            save_session(sess)
            self._send(200, {"ok": True, "profile": prof,
                             "token_mask": at[:6] + "…" + at[-4:],
                             "refresh_expire": exp})
            return

        if path == "/api/capture/start":
            r = capture_start(int(data.get("port") or 8086),
                              bool(data.get("skip_proxy")),
                              str(data.get("mode") or "pac"))
            self._send(200 if r.get("ok") else 409, r)
            return
        if path == "/api/capture/status":
            self._send(200, {"ok": True, "running": CAP["running"],
                             "mode": CAP["mode"],
                             "msg": CAP["msg"],
                             "pending": CAP["pending"],
                             "elapsed": int(time.time() - CAP["started"]) if CAP["started"] else 0,
                             "logged_in": bool(S["sess"])})
            return
        if path == "/api/capture/stop":
            capture_stop("已手动停止，代理已恢复")
            self._send(200, {"ok": True})
            return
        if path == "/api/logout":
            S["sess"] = None
            save_session(None)
            self._send(200, {"ok": True})
            return

        if path == "/api/preview":
            sess = S["sess"]
            if not sess:
                self._send(401, {"ok": False, "error": "未登录"})
                return
            br = sess.last_before_run
            if not br:
                try:
                    br = sess.before_run() or {}
                except V3Error as e:
                    self._send(200, {"ok": False, "error": str(e)})
                    return
            rule = (br.get("run_line_info") or {})
            all_pts = []
            for p in rule.get("point_list") or []:
                jw = str(p.get("jingwei") or "")
                if "," not in jw:
                    continue
                try:
                    lat, lng = float(jw.split(",")[0]), float(jw.split(",")[1])
                except ValueError:
                    continue
                all_pts.append({"id": str(p.get("id")), "name": p.get("address") or "",
                                "lat": lat, "lng": lng})
            if len(all_pts) < 2:
                self._send(400, {"ok": False, "error": "打卡点不足 2 个，无法规划"})
                return
            want = int((rule.get("point_num") or 2))
            picked = random.sample(all_pts, min(want, len(all_pts)))
            dist_km = float(data.get("distance_km") or 2.6)
            pace = int(data.get("pace") or 330)          # 秒/公里，330 = 5'30"
            pts, real_km, used, speeds = build_run(picked, dist_km, pace,
                                                   seed=data.get("seed"))
            coords = [(p["a"], p["o"]) for p in pts]
            radius = float((rule.get("log_max_distance") or 100))
            hit = cover_points([(c["a"], c["o"]) for c in pts], picked, radius)
            S["last_preview"] = {
                "pts": pts, "points": picked, "distance_km": real_km,
                "used_time": used, "pace": pace, "game_id": str(br.get("game_id") or "7"),
                "zone_id": str(br.get("run_zone_id") or ""),
                "speeds": speeds,
            }
            from lepao import realism as _R
            _sum = _R.summarize(speeds)
            self._send(200, {"ok": True, "preview": {
                "points": picked,
                "coords": [[c["a"], c["o"]] for c in pts[:2000]],
                "n": len(pts),
                "distance_km": round(real_km, 3),
                "used_time": used,
                "pace": pace,
                "covered": [h["id"] for h in hit],
                "covered_all": len(hit) == len(picked),
                "radius": radius,
                "speed_stats": _sum,
            }})
            return

        if path == "/api/submit":
            SUBMIT_STAGE["t0"] = time.time()
            _stage("precheck")
            sess = S["sess"]
            if not sess:
                self._send(401, {"ok": False, "error": "未登录"})
                return
            if not data.get("confirm"):
                self._send(400, {"ok": False, "error": "缺少 confirm=true（真实写入）"})
                return
            # 当天保护：只认服务端的 run_num（今日已跑**有效**次数）。
            # 今天提交过但被判无效的记录不该拦——名额还在。
            try:
                _stage("before_run1")
                sess.before_run()
            except V3Error:
                pass
            eff_today = int((sess.last_before_run or {}).get("run_num") or 0)
            if eff_today > 0 and not data.get("force"):
                self._send(409, {
                    "ok": False,
                    "error": f"服务端显示你今天已经有 {eff_today} 条【有效】记录，"
                             f"每天只关联 1 次成绩，再提交不会计入。确认要继续请勾选强制提交。",
                    "today_count": eff_today,
                })
                return
            lpv = S.get("last_preview")
            if not lpv:
                self._send(400, {"ok": False, "error": "先生成一次轨迹预览"})
                return
            # ---- 真机顺序：beforeRun → getTimestamp → beforeRun → stopFreeRun ----
            # 中间那次 beforeRun 会刷新服务端侧的“本次跑步”上下文，漏掉会报「跑步时间异常」
            try:
                _stage("before_run2")
                sess.before_run()
            except V3Error:
                pass
            try:
                _stage("timestamp")
                ts = sess.server_ts()
            except V3Error:
                ts = int(time.time())
            used = int(lpv["used_time"])
            start_ts = ts - used
            pts = lpv["pts"]

            # ---- 1) 轨迹点数组：a/o/s/l/d（与真机 OSS 文件同构）----
            data_arr = []
            prev = None
            acc_m = 0.0
            for i, p in enumerate(pts):
                seg = 0.0
                if prev:
                    seg = haversine_m(prev["a"], prev["o"], p["a"], p["o"])
                    acc_m += seg
                ms = int((start_ts + int(p.get("t") or 0)) * 1000)
                item = {"a": p["a"], "o": p["o"], "l": 1,
                        "d": f"{ms} {seg:.1f}_{i}"}
                if i:
                    item["s"] = round(seg, 2)
                data_arr.append(item)
                prev = p

            # 时间轴两端留富余：真机首点在 start_time 之后、末点在 end_time 之后（样本 724ms / 244ms）
            # 少这几十~几百毫秒，服务端会认为轨迹没覆盖 [start_time, end_time] → 判「跑步时间异常」
            if data_arr:
                tail0 = str(data_arr[0]["d"]).split(" ", 1)[1]
                data_arr[0]["d"] = f"{int(start_ts * 1000) + random.randint(100, 900)} {tail0}"
                if len(data_arr) > 1:
                    taill = str(data_arr[-1]["d"]).split(" ", 1)[1]
                    data_arr[-1]["d"] = f"{int(ts * 1000) + random.randint(100, 900)} {taill}"

            # ---- 2) log_data：打卡点首通过记录 ----
            log = []
            for p in lpv["points"]:
                best = None
                for i, c in enumerate(pts):
                    d = haversine_m(p["lat"], p["lng"], c["a"], c["o"])
                    if best is None or d < best[0]:
                        best = (d, i)
                if not best:
                    continue
                i = best[1]
                a2 = 0.0
                for k in range(1, i + 1):
                    a2 += haversine_m(pts[k - 1]["a"], pts[k - 1]["o"], pts[k]["a"], pts[k]["o"])
                log.append({
                    "latitude": pts[i]["a"],
                    "longitude": pts[i]["o"],          # 真机两套键都写
                    "longtitude": pts[i]["o"],         # （服务端历史拼写）
                    "point_id": p["id"],
                    "time": start_ts + int(pts[i]["t"]),   # 绝对 Unix 时间戳
                    "distance": round(a2 / 1000.0, 2),
                    "point_index": i + 1,
                })

            # ---- 3) 轨迹文件（base64(AES(json))）----
            track = {
                "start_time": start_ts,
                "end_time": ts,
                "distance": round(float(lpv["distance_km"]), 2),
                "log_data": json.dumps(log, ensure_ascii=False, separators=(",", ":")),
                "data": data_arr,
                "run_zone_id": str(lpv.get("zone_id") or ""),
            }
            txt = crypto.encrypt_data(json.dumps(track, ensure_ascii=False,
                                                separators=(",", ":")))

            from lepao.record import make_record_file
            now_ms, record_file, _fname = make_record_file()

            # ---- 4) STS + 上传 ----
            _stage("sts")
            sts = sess.get_oss_sts()
            _stage("upload")
            up_status, up_body = sess.upload_track(txt, sts, record_file, now_ms,
                                                   use_callback=False)
            if up_status not in (200, 203, 204):
                self._send(200, {"ok": False,
                                 "error": f"OSS 上传失败 HTTP {up_status}: {str(up_body)[:200]}",
                                 "record_file": record_file})
                return

            # ---- 5) 提交前再刷一次 beforeRun（真机在 stop 前必调）----
            try:
                _stage("before_run3")
                sess.before_run()
            except V3Error:
                pass
            # 步频按速度曲线反推（与距离/配速自洽），不再随机
            from lepao import realism as _R
            _sp = lpv.get("speeds") or []
            if _sp:
                steps_obj = _R.step_info_of(_sp)
                steps = steps_obj["list"]
            else:
                buckets = max(used // 60 + 1, 1)
                steps = []
                for b in range(buckets):
                    steps.append(random.randint(150, 182) if b < buckets - 1
                                 else random.randint(20, 60))
            biz = {
                "term_id": sess.term_id,          # 跑区模式必须有学期，否则不关联成绩
                "game_id": lpv["game_id"],
                "start_time": start_ts,
                "end_time": ts,
                "distance": f"{float(lpv['distance_km']):.2f}",
                "record_img": "",
                "log_data": json.dumps(log, ensure_ascii=False, separators=(",", ":")),
                "file_img": "",
                "is_running_area_valid": 1,
                "mobileDeviceId": 1,
                "mobileModel": 1,
                "mobileOsVersion": 1,
                "step_info": json.dumps({"interval": 60, "list": steps}, separators=(",", ":")),
                "step_num": sum(steps),
                "used_time": used,
                "record_file": record_file,
            }
            try:
                _stage("stop")
                j = sess.stop_run_v278(biz)
            except V3Error as e:
                self._send(200, {"ok": False, "error": str(e), "biz": biz,
                                 "record_file": record_file})
                return

            # ---- 6) 复核 ----
            rid = None
            dd = j.get("data")
            if isinstance(dd, dict):
                rid = dd.get("record_id") or dd.get("id")
            review = None
            if rid:
                try:
                    _stage("review")
                    review = sess.record_detail(rid).get("data")
                except V3Error:
                    review = None
            self._send(200, {"ok": j.get("status") == 1, "resp": j, "biz": biz,
                             "record_file": record_file, "record_id": rid,
                             "review": review})
            return

        self._send(404, {"ok": False, "error": "not found"})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8780)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--open", action="store_true", help="启动后自动用默认浏览器打开")
    a = ap.parse_args()
    SERVER_PORT["port"] = a.port        # PAC 地址要用真实端口
    s = load_session()
    if s:
        S["sess"] = s
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    fix_stuck_proxy()
    print(f"[lepao-webapp] http://{a.host}:{a.port}  AES后端={crypto.backend()}")
    if s:
        print(f"[lepao-webapp] 已恢复会话 uid={s.uid} host={s.host}")
    print("[lepao-webapp] Ctrl+C 退出")
    if a.open:
        def _open():
            time.sleep(0.8)
            url = f"http://{'127.0.0.1' if a.host in ('0.0.0.0', '') else a.host}:{a.port}"
            try:
                import webbrowser
                webbrowser.open(url)
                print(f"[lepao-webapp] 已打开浏览器 {url}")
            except Exception as e:  # noqa: BLE001
                print(f"[lepao-webapp] 打开浏览器失败({e})，请手动访问 {url}")
        threading.Thread(target=_open, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            capture_stop("控制台退出，系统代理已还原")
        except Exception:
            pass
        srv.server_close()


if __name__ == "__main__":
    main()
