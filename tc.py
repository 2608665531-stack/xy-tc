#!/usr/bin/env python3
# 云端转码：拉源直链 -> 出无密 mp4
# 2026-12-26 修：新版 ffmpeg 对「分片扩展名不在白名单」直接拒（例如分片叫 .png 的站点），
# 先试 allowed_extensions / allowed_segment_extensions，都不行就本地化分片再转。
import os, re, sys, subprocess, tempfile, urllib.request

SRC = (os.environ.get('SRC') or '').strip()
NAME = (os.environ.get('NAME') or 'out').strip()
if not SRC:
    print('no SRC'); sys.exit(2)
OUT = NAME + '.mp4'
UA = {'User-Agent': 'Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/122 Mobile Safari/537.36'}
PROTO = ['-protocol_whitelist', 'file,http,https,tcp,tls,crypto']


def _run(cmd, timeout=None):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def probe(ext_opts, src, entry):
    r = _run(['ffprobe', '-v', 'error'] + ext_opts + list(PROTO) + [
        '-select_streams', 'v:0', '-show_entries', 'stream=' + entry, '-of', 'csv=p=0', src], timeout=300)
    out = (r.stdout or '').strip()
    if r.returncode != 0:
        return ''
    return out.split('\n')[0].strip() if out else ''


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
    base = ['ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning'] + ext_opts + list(PROTO) + [
        '-i', src, '-map', '0:v:0', '-map', '0:a:0?']
    if not args:
        return base + ['-c', 'copy', '-movflags', '+faststart', OUT]
    if (os.environ.get('CODEC') or 'h265').strip().lower() == 'h264':
        venc = ['-c:v', 'libx264', '-preset', 'veryfast', '-crf', '26', '-profile:v', 'high', '-pix_fmt', 'yuv420p']
    else:
        venc = ['-c:v', 'libx265', '-preset', 'veryfast', '-crf', '34', '-tag:v', 'hvc1', '-pix_fmt', 'yuv420p']
    return base + args + venc + ['-c:a', 'aac', '-b:a', '64k', '-movflags', '+faststart', OUT]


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

args = []
if h > 480:
    args += ['-vf', 'scale=-2:480:flags=bicubic']
if fps > 28.5:
    args += ['-r', '28']
if not args:
    print('no downscale needed -> stream copy')

cmd = build(args, use_ext, use_src)
print('cmd:', ' '.join(cmd))
p = subprocess.run(cmd)
if p.returncode != 0 or not os.path.exists(OUT):
    # 再兜一层：拿不到流就本地化后重试
    print('first try rc=%s，转本地化重试' % p.returncode)
    loc = localize()
    if loc:
        cmd = build([], [], loc) if not args else build(args, [], loc)
        print('retry cmd:', ' '.join(cmd))
        subprocess.run(cmd)
if not os.path.exists(OUT) or os.path.getsize(OUT) < 1024:
    print('ERROR: 没有产出'); sys.exit(3)

size = os.path.getsize(OUT)
print('out=%s size=%d bytes (%.1f MB)' % (OUT, size, size / 1048576.0))
r = _run(['ffprobe', '-v', 'error', '-show_entries',
          'format=duration:stream=codec_name,height,width', '-of', 'default=nw=1', OUT])
print((r.stdout or '').strip())
