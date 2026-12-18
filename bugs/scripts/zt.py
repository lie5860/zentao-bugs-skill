#!/usr/bin/env python3
"""禅道 Bug 写操作的固定入口，直接调禅道接口（zentao CLI 没有「指派」和「备注」动作）。

  zt.py show    <id>                                   回读：状态、指派人、提单人、最近的历史记录
  zt.py assign  <id> <账号|opener> [-f 备注文件 | -m 备注]   指派（历史里记为「指派」），可同时带备注
  zt.py comment <id> (-f 备注文件 | -m 备注)               只加备注（历史里记为「备注」），任何状态都能加
  zt.py resolve <id> (-f 备注文件 | -m 备注) [--to 账号] [--resolution fixed] [--build trunk]
                                                       解决，默认指派回提单人
  zt.py keywords <id> <关键词>                           改关键词（传 "" 清空）
  zt.py files   <id> <目录>                             下载截图和附件
  备注类命令（assign / comment / resolve）都可加 --img 图片 [--img 图片 ...]：图片嵌进备注正文，禅道里直接看，不产生附件
  zt.py url     <id>                                   打印 Bug 的网页链接
  zt.py user    <姓名或账号片段>                          查账号

每个写操作做完都会回读并打印结果；没生效时退出码非 0。需要关闭沙箱运行（禅道域名会被沙箱拦截）。
"""
import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

CONFIG = os.environ.get("ZENTAO_CONFIG_FILE") or os.path.expanduser("~/.config/zentao/zentao.json")


def profile():
    p = load_profile()
    return p["server"].rstrip("/"), p["token"]


def load_profile():
    """取 zentao CLI 当前选中的账号（currentProfile 形如 账号@服务器地址）。"""
    try:
        with open(CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError:
        sys.exit(f"失败：找不到 {CONFIG}，请先运行 zentao login。")
    profiles = cfg.get("profiles") or []
    current = cfg.get("currentProfile")
    for p in profiles:
        if f"{p.get('account')}@{p.get('server')}" == current:
            return p
    if len(profiles) == 1:
        return profiles[0]
    sys.exit("失败：无法确定当前禅道账号，请用 zentao profile 选择，或重新 zentao login。")


def api(method, path, body=None):
    base, token = profile()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"{base}/api.php/v1{path}", data=data, method=method,
        headers={"Token": token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        sys.exit(f"失败：{method} {path} → HTTP {e.code} {e.read()[:300].decode(errors='ignore')}")
    except urllib.error.URLError as e:
        sys.exit(f"失败：连不上禅道（{e.reason}）。在沙箱里运行会被拦截，请关闭沙箱重试。")
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def api2(method, path, body=None):
    """禅道接口 v2：路径按「模块复数/ID/方法」直接映射到禅道自己的控制器方法。"""
    base, token = profile()
    req = urllib.request.Request(
        f"{base}/api.php/v2{path}", data=json.dumps(body or {}).encode(), method=method,
        headers={"Token": token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        sys.exit(f"失败：{method} {path} → HTTP {e.code} {e.read()[:300].decode(errors='ignore')}")
    except urllib.error.URLError as e:
        sys.exit(f"失败：连不上禅道（{e.reason}）。在沙箱里运行会被拦截，请关闭沙箱重试。")
    try:
        res = json.loads(raw)
    except ValueError:
        sys.exit(f"失败：{method} {path} 返回的不是 JSON：{raw[:200]!r}")
    if isinstance(res, dict) and res.get("status") == "fail":
        sys.exit(f"失败：{method} {path} → {res.get('message')}")
    return res


def account(v):
    return v.get("account") if isinstance(v, dict) else (v or "")


def plain(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or "")).strip()


def get_bug(bug_id):
    b = api("GET", f"/bugs/{bug_id}")
    if not isinstance(b, dict) or "id" not in b:
        sys.exit(f"失败：读不到 Bug {bug_id}：{str(b)[:200]}")
    return b


def read_comment(args, required=False):
    return read_text(args, required) + image_block(args, lead="<br>")


def image_block(args, lead=""):
    """--img 截图转成内嵌 <img>；超过备注上限时依次缩小，仍超就报错。"""
    images = getattr(args, "img", None) or []
    if not images:
        return ""
    base = len(read_text(args).encode())
    for width in (900, 700, 520):
        html = lead + "<br>".join(image_html(p, width) for p in images)
        if base + len(html.encode()) <= COMMENT_LIMIT:
            return html
    sys.exit(f"失败：图片太大，嵌进备注后超过 {COMMENT_LIMIT} 字节。请只截相关区域，或少放几张。")


def file_ids(b):
    fs = b.get("files") or {}
    return {int(f["id"]) for f in (fs.values() if isinstance(fs, dict) else fs)}


def forget_files(ids):
    """把图片从接口会话的「已用图片」名单（uid=1）里移除。
    禅道接口把 uid 强制成 '1'，名单跟着长期有效的接口会话一直累积；之后任何一次
    解决或编辑都会把名单里的图全部改挂到当前 Bug 上（framework/api/router.class.php
    setFormData、module/file/model.php updateObjectID）。移出名单后就不会再被搬走。"""
    base, token = profile()
    for i in ids:
        req = urllib.request.Request(f"{base}/api.php/v1/files/{i}?uid=1&action=remove", data=b"{}",
                                     method="PUT", headers={"Token": token, "Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=30).read()
        except urllib.error.URLError as e:
            print(f"警告：图片 {i} 移出名单失败（{e}），下次解决或编辑可能把它挂到别的 Bug 上。")


def guard_grabbed(bug_id, before_files):
    """解决或编辑后，检查有没有别处的图片被挂进来；有就移出名单并提示。"""
    grabbed = sorted(file_ids(get_bug(bug_id)) - before_files)
    if grabbed:
        forget_files(grabbed)
        print(f"注意：禅道把 {len(grabbed)} 个旧图片文件挂成了 Bug {bug_id} 的附件（{grabbed}），"
              "已移出名单，以后不会再被搬动。")


def read_text(args, required=False):
    text = ""
    if getattr(args, "file", None):
        text = open(args.file, encoding="utf-8").read()
    elif getattr(args, "message", None):
        text = args.message.replace("\\n", "\n")
    text = text.strip()
    if required and not text:
        sys.exit("失败：备注不能为空，用 -f 文件 或 -m 文本 传入。")
    return to_html(text)


def to_html(text):
    return text.replace("\r\n", "\n").replace("\n", "<br>")


COMMENT_LIMIT = 60000  # 禅道备注字段约 64KB，留余量


def image_html(path, width):
    """把截图转成内嵌的 data URI <img>。宽于 width 的缩小，PNG 过大时转 JPEG。
    macOS 用自带的 sips；其他系统装了 Pillow 就用 Pillow；都没有就原图嵌入（过大时由调用方报错）。"""
    import base64, shutil, tempfile
    if not os.path.isfile(path):
        sys.exit(f"失败：找不到图片 {path}")
    ext = os.path.splitext(path)[1].lower()
    mime = "image/jpeg" if ext in (".jpg", ".jpeg") else "image/png"
    data = open(path, "rb").read()
    tmp = tempfile.mkdtemp()
    try:
        if shutil.which("sips"):
            out = os.path.join(tmp, "img" + (ext or ".png"))
            shutil.copy(path, out)
            info = subprocess.run(["sips", "-g", "pixelWidth", out], capture_output=True, text=True).stdout
            m = re.search(r"pixelWidth: (\d+)", info)
            if not m:
                sys.exit(f"失败：读不出图片尺寸 {path}")
            if int(m.group(1)) > width:
                subprocess.run(["sips", "--resampleWidth", str(width), out], capture_output=True)
            data = open(out, "rb").read()
            if len(data) > 25000:
                jpg = os.path.join(tmp, "img.jpg")
                subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "70", out, "--out", jpg],
                               capture_output=True)
                if os.path.isfile(jpg) and os.path.getsize(jpg) < len(data):
                    mime, data = "image/jpeg", open(jpg, "rb").read()
        else:
            try:
                from PIL import Image
            except ImportError:
                Image = None
                print(f"提示：没有 sips 也没有 Pillow，{os.path.basename(path)} 按原图嵌入；"
                      "太大时请截小一点的区域，或 pip install Pillow", file=sys.stderr)
            if Image:
                import io
                im = Image.open(path)
                if im.width > width:
                    im = im.resize((width, round(im.height * width / im.width)))
                buf = io.BytesIO()
                im.save(buf, "PNG", optimize=True)
                mime, data = "image/png", buf.getvalue()
                if len(data) > 25000:
                    buf = io.BytesIO()
                    im.convert("RGB").save(buf, "JPEG", quality=70)
                    if buf.tell() < len(data):
                        mime, data = "image/jpeg", buf.getvalue()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    # alt 必须写在 src 前面、不自闭合：禅道只把 `<img src="data:…" … />` 这种写法转存成文件
    # （file 模块 pasteImage 的正则），转存的文件会变成附件并进入「已用图片」名单。
    # 换个写法图片就原样留在备注里，禅道页面照常显示，不产生任何文件。
    return f'<img alt="{os.path.basename(path)}" src="data:{mime};base64,{base64.b64encode(data).decode()}">'


def summary(b, tail=3):
    print(f"Bug {b['id']}｜状态 {b.get('status')}"
          f"｜解决方式 {b.get('resolution') or '-'}"
          f"｜指派 {account(b.get('assignedTo')) or '-'}"
          f"｜提单 {account(b.get('openedBy'))}"
          f"｜优先级 {b.get('pri')}｜关键词 {b.get('keywords') or '-'}")
    for a in ((b.get("actions") or [])[-tail:] if tail > 0 else []):
        c = plain(a.get("comment"))
        print(f"  {a.get('date')} {a.get('actor')} {a.get('action')}"
              + (f"：{c[:120]}{'…' if len(c) > 120 else ''}" if c else ""))


def check_last_action(b, before_count, action, comment):
    """确认写操作真的落到了历史记录里。"""
    new = (b.get("actions") or [])[before_count:]
    hit = [a for a in new if a.get("action") == action]
    if not hit:
        summary(b)
        sys.exit(f"失败：历史记录里没有新增「{action}」，操作未生效。")
    if comment and not plain(hit[-1].get("comment")):
        summary(b)
        sys.exit("失败：操作已记录，但备注没有写进去。")


def cmd_show(args):
    summary(get_bug(args.id), tail=args.tail)


def do_assign(bug_id, to, comment):
    before = get_bug(bug_id)
    if to == "opener":
        to = account(before.get("openedBy"))
    if not to:
        sys.exit("失败：没有指派对象。")
    body = {"assignedTo": to}
    if comment:
        body["comment"] = comment
    api("POST", f"/bugs/{bug_id}/assign", body)
    after = get_bug(bug_id)
    check_last_action(after, len(before.get("actions") or []), "assigned", comment)
    if account(after.get("assignedTo")) != to:
        summary(after)
        sys.exit(f"失败：指派人不是 {to}。")
    summary(after, tail=1)


def cmd_assign(args):
    do_assign(args.id, args.to, read_comment(args))


def cmd_comment(args):
    comment = read_comment(args, required=True)
    before = get_bug(args.id)
    api2("POST", f"/actions/comment?objectType=bug&objectID={args.id}", {"comment": comment})
    after = get_bug(args.id)
    check_last_action(after, len(before.get("actions") or []), "commented", comment)
    summary(after, tail=1)


def cmd_resolve(args):
    comment = read_comment(args, required=True)
    before = get_bug(args.id)
    if before.get("status") != "active":
        summary(before)
        sys.exit(f"失败：Bug {args.id} 状态是 {before.get('status')}，不是 active，不能解决。")
    to = args.to or account(before.get("openedBy"))
    api2("PUT", f"/bugs/{args.id}/resolve", {"resolution": args.resolution, "resolvedBuild": args.build,
                                            "assignedTo": to, "comment": comment})
    after = get_bug(args.id)
    if after.get("status") != "resolved":
        summary(after)
        sys.exit("失败：解决未生效。")
    check_last_action(after, len(before.get("actions") or []), "resolved", comment)
    guard_grabbed(args.id, file_ids(before))
    if account(after.get("assignedTo")) != to:
        do_assign(args.id, to, "")
        return
    summary(after, tail=1)


def cmd_keywords(args):
    before_files = file_ids(get_bug(args.id))
    api2("PUT", f"/bugs/{args.id}", {"keywords": args.keywords})
    after = get_bug(args.id)
    if (after.get("keywords") or "") != args.keywords:
        summary(after)
        sys.exit("失败：关键词未生效。")
    guard_grabbed(args.id, before_files)
    summary(after, tail=0)


def cmd_files(args):
    b = get_bug(args.id)
    os.makedirs(args.dir, exist_ok=True)
    ids = {}
    for fid in re.findall(r"fileID=(\d+)", b.get("steps") or ""):
        ids[fid] = f"{args.id}-{fid}.png"
    files = b.get("files") or {}
    for f in (files.values() if isinstance(files, dict) else files):
        if isinstance(f, dict) and f.get("id"):
            name = os.path.basename(str(f.get("title") or f["id"]))
            ext = f.get("extension") or ""
            if ext and not name.endswith("." + ext):
                name += "." + ext
            ids[str(f["id"])] = f"{args.id}-{f['id']}-{name}"
    for a in b.get("actions") or []:
        for fid in re.findall(r"fileID=(\d+)", a.get("comment") or ""):
            ids.setdefault(fid, f"{args.id}-{fid}.png")
    if not ids:
        print("没有截图或附件。")
    for fid, name in ids.items():
        raw = api("GET", f"/files/{fid}")
        if isinstance(raw, (dict, list)):
            print(f"  跳过 {fid}：{str(raw)[:100]}")
            continue
        path = os.path.join(args.dir, name)
        open(path, "wb").write(raw)
        print(f"  {path}")


def cmd_url(args):
    p = load_profile()
    base, conf = p["server"].rstrip("/"), p.get("serverConfig") or {}
    if str(conf.get("requestType", "GET")).upper().startswith("PATH_INFO"):
        fix = conf.get("requestFix") or "-"
        print(f"{base}/bug{fix}view{fix}{args.id}.html")
    else:
        print(f"{base}/index.php?{conf.get('moduleVar') or 'm'}=bug&{conf.get('methodVar') or 'f'}=view&bugID={args.id}")


def cmd_user(args):
    res = api("GET", "/users?limit=1000")
    users = res.get("users", []) if isinstance(res, dict) else []
    hit = [u for u in users if args.keyword in (u.get("realname") or "") or args.keyword in (u.get("account") or "")]
    for u in hit:
        print(f"{u.get('realname')}\t{u.get('account')}\t{u.get('role') or ''}")
    if not hit:
        sys.exit(f"没找到「{args.keyword}」。")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def with_comment(p):
        p.add_argument("-f", "--file", help="备注文件（纯文本，换行自动转成禅道换行）")
        p.add_argument("-m", "--message", help="备注文本（短备注用）")
        p.add_argument("--img", action="append", help="嵌进备注正文的截图，可重复；自动缩放压缩")

    p = sub.add_parser("show"); p.add_argument("id", type=int)
    p.add_argument("--tail", type=int, default=5); p.set_defaults(fn=cmd_show)
    p = sub.add_parser("assign"); p.add_argument("id", type=int); p.add_argument("to")
    with_comment(p); p.set_defaults(fn=cmd_assign)
    p = sub.add_parser("comment"); p.add_argument("id", type=int)
    with_comment(p); p.set_defaults(fn=cmd_comment)
    p = sub.add_parser("resolve"); p.add_argument("id", type=int); with_comment(p)
    p.add_argument("--to"); p.add_argument("--resolution", default="fixed")
    p.add_argument("--build", default="trunk"); p.set_defaults(fn=cmd_resolve)
    p = sub.add_parser("keywords"); p.add_argument("id", type=int); p.add_argument("keywords")
    p.set_defaults(fn=cmd_keywords)
    p = sub.add_parser("files"); p.add_argument("id", type=int); p.add_argument("dir")
    p.set_defaults(fn=cmd_files)
    p = sub.add_parser("url"); p.add_argument("id", type=int); p.set_defaults(fn=cmd_url)
    p = sub.add_parser("user"); p.add_argument("keyword"); p.set_defaults(fn=cmd_user)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
