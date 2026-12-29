#!/usr/bin/env python3
# 云端转码（独立版）：
#   输入  SRC（m3u8 / mp4 直链）→ 输出无密 mp4（H.265 / 28fps / CRF 0-51）
#   只判断有没有产出（文件存在且非空）；短视频出几 MB 属正常，不做大小/时长门槛。
# 环境变量：
#   SRC   必需，源直链
#   NAME  可选，输出文件名（不含 .mp4），默认 out
#   CRF   可选，0-51，默认 34
#   FPS   可选，帧率，默认 28（1-120）
#   RES   可选，目标高度（360/480/540/720/1080…），默认 480；0 = 不缩放
#   ABR   可选，音频码率（32k/48k/64k/96k/128k…），默认 64k
#   AC    可选，声道数 1/2，默认 2
#   ACODEC 可选，aac(默认) / copy（原音直通，不重压）
# 退出码：0 成功  2 缺参数  3 没有产出
import os, re, sys, json, subprocess, tempfile, urllib.request

SRC = (os.environ.get('SRC') or '').strip()
NAME = (os.environ.get('NAME') or 'out').strip()
CRF = (os.environ.get('CRF') or '34').strip()
try:
    _v = int(float(CRF))
    CRF = str(max(0, min(51, _v)))   # CRF 0-51，正常转码器全档位都收
except Exception:
    CRF = '34'
def _num(k, dft, lo, hi):
    v = (os.environ.get(k) or '').strip()
    try:
        return max(lo, min(hi, int(float(v))))
    except Exception:
        return dft


FPS = _num('FPS', 28, 1, 120)            # 帧率，默认 28
RES = _num('RES', 480, 0, 2160)          # 目标高度，0 = 不缩放
ABR = (os.environ.get('ABR') or '64k').strip() or '64k'
if not re.match(r'^\d+[kK]$', ABR):
    ABR = '64k'
ABR = ABR.lower()
AC = _num('AC', 2, 1, 2)                 # 声道，1/2
ACODEC = 'copy' if (os.environ.get('ACODEC') or '').strip().lower() in ('copy', 'passthrough', 'original') else 'aac'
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
    try:
        txt = http_get(SRC).decode('utf-8', 'ignore')
    except Exception as e:
        print('localize: 拉清单失败 %s' % e); return None
    if not txt.lstrip().startswith('#EXTM3U'):
        print('localize: 源不是 m3u8 文本，跳过本地化'); return None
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
            try:
                data = http_get(abspath(SRC, s))
            except Exception as e:
                print('localize: 分片 %s 失败 %s' % (fn, e)); return None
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
    # 编码器固定 x265 / veryfast / CRF 按传入 / 帧率按传入
    venc = ['-c:v', 'libx265', '-preset', 'veryfast', '-crf', CRF,
            '-tag:v', 'hvc1', '-pix_fmt', 'yuv420p', '-r', str(FPS)]
    if ACODEC == 'copy':
        aenc = ['-c:a', 'copy']
    else:
        aenc = ['-c:a', 'aac', '-b:a', ABR, '-ac', str(AC)]
    return base + args + venc + aenc + ['-movflags', '+faststart', '-f', 'mp4', OUT]


# 只有 HLS(m3u8) 才需要绕扩展名白名单；mp4 直链带这些选项会让 ffmpeg 报 "Option not found"
IS_HLS = ('.m3u8' in SRC.lower()) or ('/hls/' in SRC.lower())
CAND = ([['-allowed_extensions', 'ALL'], ['-allowed_segment_extensions', 'ALL'], []] if IS_HLS else [[]])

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
    print('probe h=0')
    loc = localize() if IS_HLS else None
    if loc:
        hh = probe(['-allowed_extensions', 'ALL'], loc, 'height')
        h = int(hh) if hh.isdigit() else 0
        use_src = loc
        print('localize probe h=%s' % h)
    else:
        print('非 HLS 或本地化失败，直接按原链转')

src_dur = duration_of(use_src, use_ext)
print('src duration=%s' % src_dur)

# 分辨率按目标高度缩：源高 > 目标才缩；RES=0 表示保持源分辨率
args = []
if RES > 0 and (h > RES or h == 0):
    args += ['-vf', 'scale=-2:%d:flags=bicubic' % RES]

print('params: crf=%s fps=%s res=%s abr=%s ac=%s acodec=%s' % (CRF, FPS, RES or '源', ABR, AC, ACODEC))
cmd = build(args, use_ext, use_src)
print('cmd:', ' '.join(cmd))
p = subprocess.run(cmd)
if p.returncode != 0 or not os.path.exists(OUT):
    print('first try rc=%s' % p.returncode)
    loc = localize() if IS_HLS else None
    if loc:
        src_dur = src_dur or duration_of(loc, ['-allowed_extensions', 'ALL'])
        cmd = build(args, [], loc)
        print('retry cmd:', ' '.join(cmd))
        subprocess.run(cmd)
    elif not IS_HLS:
        print('非 HLS 源，不做本地化重试')

# ---------------- 出件检查 ----------------
# 只判断「有没有产出」：成品本来就是几 MB 的短视频也很正常，不做大小/时长门槛。
if not os.path.exists(OUT) or os.path.getsize(OUT) <= 0:
    print('ERROR: 没有产出'); sys.exit(3)

size = os.path.getsize(OUT)
out_dur = duration_of(OUT, [])
print('out=%s size=%d bytes (%.2f MB) dur=%.1fs' % (OUT, size, size / 1048576.0, out_dur))

info = {'ok': True, 'size': size, 'dur': round(out_dur, 1), 'src_dur': round(src_dur, 1),
        'crf': CRF, 'fps': FPS, 'res': RES, 'abr': ABR, 'ac': AC, 'acodec': ACODEC}
with open('result.json', 'w', encoding='utf-8') as f:
    json.dump(info, f, ensure_ascii=False)

print('OK %s' % json.dumps(info, ensure_ascii=False))
