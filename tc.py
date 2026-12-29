#!/usr/bin/env python3
# 云端转码（独立版）：
#   输入  SRC（m3u8 / mp4 直链）→ 输出无密 mp4（H.265 / 28fps / CRF 34|36|38）
#   产物落盘前做完整性校验，断流残片一律判失败（exit 3），不再让 2MB 残片冒充成功。
# 环境变量：
#   SRC   必需，源直链
#   NAME  可选，输出文件名（不含 .mp4），默认 out
#   CRF   可选，34 / 36 / 38，默认 34
# 退出码：0 成功  2 缺参数  3 转码失败/产物不完整
import os, re, sys, json, subprocess, tempfile, urllib.request

SRC = (os.environ.get('SRC') or '').strip()
NAME = (os.environ.get('NAME') or 'out').strip()
CRF = (os.environ.get('CRF') or '34').strip()
if CRF not in ('34', '36', '38'):
    CRF = '34'
FPS = 28
OUT = NAME + '.mp4'
UA = {'User-Agent': 'Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/122 Mobile Safari/537.36'}
PROTO = ['-protocol_whitelist', 'file,http,https,tcp,tls,crypto']

if not SRC:
    print('no SRC'); sys.exit(2)


def _run(cmd, timeout=None):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def probe(ext_opts, src, entry, fmt=False):
    if fmt:
        args = ['ffprobe', '-v', 'error'] + ext_opts + list(PROTO) + ['-show_entries', 'format=' + entry, '-of', 'csv=p=0', src]
    else:
        args = ['ffprobe', '-v', 'error'] + ext_opts + list(PROTO) + ['-select_streams', 'v:0', '-show_entries', 'stream=' + entry, '-of', 'csv=p=0', src]
    r = _run(args, timeout=300)
    out = (r.stdout or '').strip()
    if r.returncode != 0:
        return ''
    return out.split('\n')[0].strip() if out else ''


def duration_of(src, ext_opts):
    d = probe(ext_opts, src, 'duration', fmt=True)
    try:
        return float(d)
    except Exception:
        return 0.0


def http_get(url, timeout=120):
    req = urllib.request.Request(url, headers=UA)
    return urllib.request.urlopen(req, timeout=timeout).read()


def abspath(base, u):
    if u.startswith('http://') or u.startswith('https://'):
        return u
    m = re.match(r'(https?://[^/]+)', base)
    host = m.group(1) if m else ''
    if u.startswith('/'):
        return host + u
    return base.rsplit('/', 1)[0] + '/' + u


def localize():
    """把远端 m3u8 的分片全下成本地 .ts（内容仍是密文，KEY 保留远端地址交给 ffmpeg 解），
    再交一条本地 m3u8 给 ffmpeg，绕开扩展名白名单。"""
    print('localize: 下载分片到本地')
    txt = http_get(SRC).decode('utf-8', 'ignore')
    if '#EXT-X-BYTERANGE' in txt or '#EXT-X-MAP' in txt:
        print('localize: 带 BYTERANGE/MAP，走不了本地化'); return None
    d = tempfile.mkdtemp()
    lines, n = [], 0
    for ln in txt.splitlines():
        s = ln.strip()
        if s.startswith('#EXT-X-KEY'):
            s = re.sub(r'URI="([^"]+)"', lambda m: 'URI="%s"' % abspath(SRC, m.group(1)), s)
            lines.append(s)
        elif s.startswith('#EXT-X-MEDIA') or s.startswith('#EXT-X-STREAM'):
            lines.append(s)
        elif s and not s.startswith('#'):
            fn = 'seg%d.ts' % n
            n += 1
            data = http_get(abspath(SRC, s))
            with open(os.path.join(d, fn), 'wb') as f:
                f.write(data)
            lines.append(fn)
        else:
            lines.append(s)
    p = os.path.join(d, 'local.m3u8')
    with open(p, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')
    print('localize: %d 个分片 -> %s' % (n, p))
    return p


def build(args, ext_opts, src):
    base = ['ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning', '-xerror'] + ext_opts + list(PROTO) + [
        '-i', src, '-map', '0:v:0', '-map', '0:a:0?']
    # 编码器固定 x265 / veryfast / CRF 34|36|38 / 28fps
    venc = ['-c:v', 'libx265', '-preset', 'veryfast', '-crf', CRF,
            '-tag:v', 'hvc1', '-pix_fmt', 'yuv420p', '-r', str(FPS)]
    return base + args + venc + ['-c:a', 'aac', '-b:a', '64k', '-ac', '2',
                                 '-movflags', '+faststart', '-f', 'mp4', OUT]


CAND = [['-allowed_extensions', 'ALL'], ['-allowed_segment_extensions', 'ALL'], []]

use_src, use_ext, h, fps = SRC, [], 0, 0.0
for ext in CAND:
    hh = probe(ext, SRC, 'height')
    if hh:
        h = int(hh) if hh.isdigit() else 0
        rf = probe(ext, SRC, 'r_frame_rate')
        if '/' in rf:
            a, b = rf.split('/')[:2]
            if a.isdigit() and b.isdigit() and int(b):
                fps = round(int(a) / int(b), 2)
        use_ext, use_src = ext, SRC
        print('probe ok with %s -> h=%s fps=%s' % (ext or ['default'], h, fps))
        break
else:
    print('probe h=0，转本地化分片')
    loc = localize()
    if loc:
        hh = probe(['-allowed_extensions', 'ALL'], loc, 'height')
        h = int(hh) if hh.isdigit() else 0
        use_src = loc
        print('localize probe h=%s' % h)

src_dur = duration_of(use_src, use_ext)
print('src duration=%s' % src_dur)

# 源高 > 480 才缩；帧率固定 28
args = []
if h > 480:
    args += ['-vf', 'scale=-2:480:flags=bicubic']

cmd = build(args, use_ext, use_src)
print('cmd:', ' '.join(cmd))
p = subprocess.run(cmd)
if p.returncode != 0 or not os.path.exists(OUT):
    print('first try rc=%s，转本地化重试' % p.returncode)
    loc = localize()
    if loc:
        src_dur = src_dur or duration_of(loc, ['-allowed_extensions', 'ALL'])
        cmd = build(args, [], loc)
        print('retry cmd:', ' '.join(cmd))
        subprocess.run(cmd)

# ---------------- 完整性校验 ----------------
if not os.path.exists(OUT):
    print('ERROR: 没有产出'); sys.exit(3)

size = os.path.getsize(OUT)
out_dur = duration_of(OUT, [])
print('out=%s size=%d bytes (%.1f MB) dur=%.1fs' % (OUT, size, size / 1048576.0, out_dur))

MIN_BYTES = 4 * 1024 * 1024  # 4MB 以下一律视为残片
fail = []
if size < MIN_BYTES:
    fail.append('产物过小(%.1fMB<4MB)' % (size / 1048576.0))
if src_dur > 0 and out_dur > 0 and out_dur < src_dur * 0.95:
    fail.append('时长不足(%.0fs/源%.0fs)' % (out_dur, src_dur))
if out_dur <= 0:
    fail.append('产物无时长信息(可能未封好)')

info = {'ok': not fail, 'size': size, 'dur': round(out_dur, 1), 'src_dur': round(src_dur, 1),
        'crf': CRF, 'fps': FPS, 'reason': ';'.join(fail)}
with open('result.json', 'w', encoding='utf-8') as f:
    json.dump(info, f, ensure_ascii=False)

if fail:
    print('ERROR: ' + ';'.join(fail)); sys.exit(3)
print('OK %s' % json.dumps(info, ensure_ascii=False))
