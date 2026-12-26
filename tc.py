#!/usr/bin/env python3
import os, subprocess, sys

SRC = os.environ.get('SRC', '').strip()
NAME = (os.environ.get('NAME') or 'out').strip()
if not SRC:
    print('no SRC'); sys.exit(2)

OUT = NAME + '.mp4'

def probe(entry):
    try:
        r = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0',
                            '-show_entries', 'stream=' + entry, '-of', 'csv=p=0', SRC],
                           capture_output=True, text=True, timeout=300)
        out = r.stdout.strip()
        return out.split('\n')[0].strip() if out else ''
    except Exception as e:
        print('probe fail', e)
        return ''

h = probe('height')
h = int(h) if h.isdigit() else 0
rf = probe('r_frame_rate')
fps = 0.0
if '/' in rf:
    n, d = rf.split('/')[:2]
    if n.isdigit() and d.isdigit() and int(d):
        fps = round(int(n) / int(d), 2)
print('probe h=%s fps=%s' % (h, fps))

CODEC = (os.environ.get('CODEC') or 'h265').strip().lower()

args = []
if h > 480:
    args += ['-vf', 'scale=-2:480:flags=bicubic']
if fps > 28.5:
    args += ['-r', '28']

base = ['ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning',
        '-i', SRC, '-map', '0:v:0', '-map', '0:a:0?']

if not args:
    print('no downscale needed -> stream copy')
    cmd = base + ['-c', 'copy', '-movflags', '+faststart', OUT]
else:
    if CODEC == 'h264':
        venc = ['-c:v', 'libx264', '-preset', 'veryfast', '-crf', '26',
                '-profile:v', 'high', '-pix_fmt', 'yuv420p']
    else:
        venc = ['-c:v', 'libx265', '-preset', 'veryfast', '-crf', '34',
                '-tag:v', 'hvc1', '-pix_fmt', 'yuv420p']
    cmd = base + args + venc + ['-c:a', 'aac', '-b:a', '64k', '-movflags', '+faststart', OUT]

print('cmd:', ' '.join(cmd))
p = subprocess.run(cmd)
print('ffmpeg rc=', p.returncode)
if p.returncode != 0 or not os.path.exists(OUT):
    sys.exit(3)

size = os.path.getsize(OUT)
print('out=%s size=%d bytes (%.1f MB)' % (OUT, size, size / 1048576.0))
r = subprocess.run(['ffprobe', '-v', 'error', '-show_entries',
                    'format=duration:stream=codec_name,height,width', '-of', 'default=nw=1', OUT],
                   capture_output=True, text=True)
print(r.stdout.strip())
