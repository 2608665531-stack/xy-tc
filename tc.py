#!/usr/bin/env python3
# 云端转码（独立版 v1.3）：
#   视频模式：输入 SRC（m3u8 / mp4 直链）→ 输出无密 mp4（H.265）
#   音频模式：输入 SRC（各平台加密音频 / 普通音频直链）→ 解密（um）→ 输出 mp3
#   出件只判断「有没有产出」；短视频/音频出几 MB 属正常，不做大小/时长门槛。
# 环境变量：
#   SRC     必需，源直链
#   NAME    可选，输出文件名（不含 .mp4），默认 out
#   CRF     可选，0-51，默认 34
#   FPS     可选，帧率 1-120，默认 28
#   RES     可选，目标高度 360/480/540/720/1080…，默认 480；0 = 不缩放
#   ABR     可选，音频码率 32k/48k/64k/96k/128k，默认 64k
#   AC      可选，声道 1/2，默认 2
#   ACODEC  可选，aac(默认) / copy(原音直通)
#   PRESET  可选，x265 预设 ultrafast..placebo，默认 veryfast
#   KIND    可选 auto(默认)/video/audio；auto 时按 URL 扩展名判断
#   MP3BR   可选 音频模式 mp3 码率 32k-320k，默认 320k（源本身是 mp3 时原样直通）
#   UM_BIN  可选 um（unlock-music CLI）路径，默认取 PATH 里的 um
# 退出码：0 成功  2 缺参数  3 没有产出
import os, re, sys, json, subprocess, tempfile, time, urllib.request, posixpath, shutil
from concurrent.futures import ThreadPoolExecutor

SRC = (os.environ.get('SRC') or '').strip()
NAME = (os.environ.get('NAME') or 'out').strip()
NAME = re.sub(r'[^A-Za-z0-9_.-]', '_', NAME).strip('.') or 'out'   # 文件名只留安全字符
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
PRESET = (os.environ.get('PRESET') or 'veryfast').strip().lower()
if PRESET not in ('ultrafast', 'superfast', 'veryfast', 'faster', 'fast', 'medium', 'slow', 'slower', 'veryslow', 'placebo'):
    PRESET = 'veryfast'

# ---------------- 音频参数 ----------------
KIND = (os.environ.get('KIND') or 'auto').strip().lower()
if KIND not in ('auto', 'video', 'audio'):
    KIND = 'auto'
MP3BR = (os.environ.get('MP3BR') or '320k').strip().lower()
if not re.match(r'^\d+[kK]$', MP3BR) or not (32 <= int(MP3BR[:-1]) <= 320):
    MP3BR = '320k'
UM = os.environ.get('UM_BIN') or 'um'

# 各平台加密格式（unlock-music 支持范围）
ENC_EXTS = {'ncm', 'qmc0', 'qmc2', 'qmc3', 'qmc4', 'qmc6', 'qmc8', 'qmcflac', 'qmcogg', 'tkm',
            'mflac', 'mflac0', 'mflac1', 'mflac2', 'mflaca', 'mflach', 'mflacl', 'mflacm',
            'mgg', 'mgg0', 'mgg1', 'mgg2', 'mgga', 'mggh', 'mggl', 'mggm',
            'kgm', 'kgma', 'kgg', 'vpr', 'kwm', 'xm', 'tm0', 'tm2', 'tm3', 'tm6', 'x2m', 'x3m',
            'bkcmp3', 'bkcflac', 'bkcogg', 'bkcwav', 'bkcwma', 'bkcm4a', 'bkcape', 'mmp4', 'ofl_en'}
PLAIN_AUDIO_EXTS = {'mp3', 'flac', 'wav', 'm4a', 'aac', 'ogg', 'wma', 'ape', 'opus'}


def _url_ext(url):
    path = re.split(r'[?#]', url, 1)[0]
    base = path.rsplit('/', 1)[-1].lower()
    for e in ('kgm.flac', 'vpr.flac'):
        if base.endswith('.' + e):
            return e
    return base.rsplit('.', 1)[-1] if '.' in base else ''


SRC_EXT = _url_ext(SRC) if SRC else ''
IS_AUDIO = KIND == 'audio' or (KIND == 'auto' and (SRC_EXT in ENC_EXTS or SRC_EXT in PLAIN_AUDIO_EXTS))
# NAME 里自带 .mp4/.mp3 之类的扩展名先摘掉，最终扩展名由模式决定
NAME = re.sub(r'\.(mp4|mp3|m4a|mkv|flv|ts)$', '', NAME, flags=re.I) or 'out'
OUT = NAME + ('.mp3' if IS_AUDIO else '.mp4')
ERR_JSON = 'error.json'
UA = {'User-Agent': 'Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/122 Mobile Safari/537.36'}
PROTO = ['-protocol_whitelist', 'file,http,https,tcp,tls,crypto']
MAP_CACHE = {}   # 同一个分片 URL 只下一次（BYTERANGE 复用）

if not SRC:
    print('no SRC'); sys.exit(2)


def _run(cmd, timeout=None):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def http_get(url, timeout=120, tries=3):
    """带重试的下载；HTTP 错误也重试，最后抛出。"""
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last = e
            time.sleep(1.5 * (i + 1))
    raise last


def download_to(url, dest, timeout=600, tries=3):
    """流式下载到文件（大音频不占内存），带重试；返回字节数。"""
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r, open(dest, 'wb') as f:
                while True:
                    b = r.read(1 << 16)
                    if not b:
                        break
                    f.write(b)
            return os.path.getsize(dest)
        except Exception as e:
            last = e
            time.sleep(1.5 * (i + 1))
    raise last


def probe(ext_opts, src, entry, fmt=False):
    if fmt:
        args = ['ffprobe', '-v', 'error'] + ext_opts + list(PROTO) + ['-show_entries', 'format=' + entry, '-of', 'csv=p=0', src]
    else:
        args = ['ffprobe', '-v', 'error'] + ext_opts + list(PROTO) + ['-select_streams', 'v:0', '-show_entries', 'stream=' + entry, '-of', 'csv=p=0', src]
    try:
        r = _run(args, timeout=300)
    except Exception:
        return ''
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


def audio_codec(ext_opts, src):
    """源第一条音轨的编码名；没有音轨返回 ''。"""
    args = ['ffprobe', '-v', 'error'] + ext_opts + list(PROTO) + [
        '-select_streams', 'a:0', '-show_entries', 'stream=codec_name', '-of', 'csv=p=0', src]
    try:
        r = _run(args, timeout=120)
    except Exception:
        return ''
    return (r.stdout or '').strip().split('\n')[0].strip().lower()


def abspath(base, u):
    """把清单里的相对地址拼成绝对地址（顺带把 ../ 归一化）。"""
    u = u.strip()
    if u.startswith('http://') or u.startswith('https://'):
        return u
    m = re.match(r'(https?://[^/]+)(/.*)?$', base)
    host, bpath = (m.group(1), m.group(2) or '/') if m else ('', '/')
    if u.startswith('//'):
        return 'https:' + u
    if u.startswith('/'):
        return host + u
    joined = posixpath.normpath(posixpath.join(bpath.rsplit('/', 1)[0] + '/', u))
    return host + joined


def pick_variant(txt, base):
    """master playlist：挑 BANDWIDTH 最高的那条子清单（同样带宽优先高分辨率）。"""
    lines = [l.strip() for l in txt.splitlines()]
    best, best_key = None, (-1, -1)
    for i, s in enumerate(lines):
        if s.startswith('#EXT-X-STREAM-INF'):
            bw = re.search(r'BANDWIDTH=(\d+)', s)
            rs = re.search(r'RESOLUTION=(\d+)x(\d+)', s)
            cur_key = (int(bw.group(1)) if bw else 0, int(rs.group(2)) if rs else 0)
            # 下一行非注释且非空就是子清单地址
            for j in range(i + 1, len(lines)):
                if lines[j] and not lines[j].startswith('#'):
                    if cur_key > best_key:
                        best_key, best = cur_key, lines[j]
                    break
    return abspath(base, best) if best else None


def localize():
    """把远端 HLS 落成本地：分片并发下到本地、改写 KEY/MAP/分片地址，
    再交一条本地 m3u8 给 ffmpeg，绕开扩展名白名单与分片偶发失败。"""
    print('localize: 拉清单')
    base_url = SRC
    try:
        txt = http_get(SRC).decode('utf-8', 'ignore')
    except Exception as e:
        print('localize: 清单拉取失败 %s' % e); return None
    if not txt.lstrip().startswith('#EXTM3U'):
        print('localize: 源不是 m3u8 文本，跳过本地化'); return None

    # master → 选码率最高的子清单
    if '#EXT-X-STREAM-INF' in txt:
        sub = pick_variant(txt, SRC)
        if not sub:
            print('localize: master 里没找到子清单'); return None
        print('localize: master → %s' % sub)
        base_url = sub
        try:
            txt = http_get(sub).decode('utf-8', 'ignore')
        except Exception as e:
            print('localize: 子清单拉取失败 %s' % e); return None

    d = tempfile.mkdtemp()
    lines = [l.strip() for l in txt.splitlines()]
    has_byterange = '#EXT-X-BYTERANGE' in txt
    has_map = '#EXT-X-MAP' in txt

    # 每个分片 URL 映射一个本地文件（同一 URL 多段只下一次，BYTERANGE 走整文件）
    plan, n = [], 0
    for ln in lines:
        if not ln or ln.startswith('#'):
            continue
        u = abspath(base_url, ln)
        if u not in MAP_CACHE:
            MAP_CACHE[u] = ('blob%d.ts' if has_byterange else 'seg%d.ts') % n
            n += 1
        plan.append((u, MAP_CACHE[u]))

    uniq, seen = [], set()
    for u, fn in plan:
        if u in seen:
            continue
        seen.add(u)
        uniq.append((u, fn))

    print('localize: %d 个分片（%s）' % (len(uniq), 'byerange' if has_byterange else '常规'))

    def fetch(item):
        u, fn = item
        data = http_get(u, tries=3)
        with open(os.path.join(d, fn), 'wb') as f:
            f.write(data)
        return fn

    try:
        with ThreadPoolExecutor(max_workers=6) as ex:
            list(ex.map(fetch, uniq))
    except Exception as e:
        print('localize: 分片下载失败 %s' % e); return None

    # 初始化段（fMP4 / CMAF）；每个 MAP 行对应一个本地文件
    map_map = {}
    if has_map:
        idx = 0
        for ln in lines:
            if not ln.startswith('#EXT-X-MAP'):
                continue
            m = re.search(r'URI="([^"]+)"', ln)
            if not m:
                continue
            u = abspath(base_url, m.group(1))
            fn = 'init%d.mp4' % idx
            idx += 1
            try:
                with open(os.path.join(d, fn), 'wb') as f:
                    f.write(http_get(u))
            except Exception as e:
                print('localize: 初始化段失败 %s' % e); return None
            map_map[ln] = fn
            print('localize: 初始化段 -> %s' % fn)

    # 重写清单：KEY 留远端绝对地址（ffmpeg 自己解密），分片/MAP 换成本地文件
    out = []
    for ln in lines:
        if ln.startswith('#EXT-X-KEY'):
            out.append(re.sub(r'URI="([^"]+)"', lambda m: 'URI="%s"' % abspath(base_url, m.group(1)), ln))
        elif ln.startswith('#EXT-X-MAP'):
            out.append(re.sub(r'URI="([^"]+)"', lambda m: 'URI="%s"' % map_map[ln], ln))
        elif ln and not ln.startswith('#'):
            out.append(MAP_CACHE[abspath(base_url, ln)])
        else:
            out.append(ln)

    p = os.path.join(d, 'local.m3u8')
    with open(p, 'w', encoding='utf-8') as f:
        f.write('\n'.join(out) + '\n')
    print('localize: 本地清单 -> %s' % p)
    return p


def build(args, ext_opts, src, acodec=None):
    acodec = acodec or ACODEC
    base = ['ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning', '-xerror'] + ext_opts + list(PROTO) + [
        '-i', src, '-map', '0:v:0', '-map', '0:a:0?']
    venc = ['-c:v', 'libx265', '-preset', PRESET, '-crf', CRF,
            '-tag:v', 'hvc1', '-pix_fmt', 'yuv420p', '-r', str(FPS),
            '-max_muxing_queue_size', '1024']
    if acodec == 'copy':
        aenc = ['-c:a', 'copy']
    else:
        aenc = ['-c:a', 'aac', '-b:a', ABR, '-ac', str(AC)]
    return base + args + venc + aenc + ['-movflags', '+faststart', '-f', 'mp4', OUT]


def fail(msg):
    """把失败原因写成 error.json，workflow 会连它一起挂到 Release，客户端能读到真因。
    顺手把残缺的 mp4 删掉，免得 workflow 误把它当成品发布。"""
    print('ERROR: %s' % msg)
    try:
        if os.path.exists(OUT):
            os.remove(OUT)
    except Exception:
        pass
    try:
        info = {'ok': False, 'reason': msg, 'src': SRC, 'kind': ('audio' if IS_AUDIO else 'video')}
        if IS_AUDIO:
            info.update({'src_fmt': SRC_EXT, 'mp3br': MP3BR})
        else:
            info.update({'crf': CRF, 'fps': FPS, 'res': RES, 'abr': ABR, 'ac': AC,
                         'acodec': ACODEC, 'preset': PRESET})
        with open(ERR_JSON, 'w', encoding='utf-8') as f:
            json.dump(info, f, ensure_ascii=False)
    except Exception:
        pass
    sys.exit(3)


def run_ffmpeg(cmd):
    """跑 ffmpeg，把 stderr 落盘（失败时取尾部写进 error.json），返回 (rc, 末尾错误行)。"""
    log = os.path.join(tempfile.gettempdir(), 'ff_%d.log' % os.getpid())
    with open(log, 'w', encoding='utf-8', errors='ignore') as lf:
        p = subprocess.run(cmd, stderr=lf, stdout=subprocess.DEVNULL)
    tail = ''
    try:
        with open(log, 'r', encoding='utf-8', errors='ignore') as lf:
            rows = [x.strip() for x in lf.read().splitlines() if x.strip()]
        rows = [x for x in rows if not x.startswith('x265 [info]') and not x.startswith('  x265')]
        tail = ' | '.join(rows[-2:])[:300]
        for x in rows[-12:]:
            print('  ffmpeg:', x[:300])
    except Exception:
        pass
    return p.returncode, tail


# ================= 音频模式：解密（um）→ mp3 =================
ANSI = re.compile(r'\x1b\[[0-9;]*m')
KGM_MAGIC = bytes([0x7C, 0xD5, 0x32, 0xEB, 0x86, 0x02, 0x7F, 0x4B,
                   0xA8, 0xAF, 0xA6, 0x8E, 0x0F, 0xFF, 0x99, 0x14])
VPR_MAGIC = bytes([0x05, 0x28, 0xBC, 0x96, 0xE9, 0xE4, 0x5A, 0x43,
                   0x91, 0xAA, 0xBD, 0xD0, 0x7A, 0xF5, 0x36, 0x31])


def _um_msg(text):
    """从 um 日志里抽一句人话的失败原因。"""
    t = ANSI.sub('', text or '')
    m = re.findall(r'"error"\s*:\s*"((?:[^"\\]|\\.)*)"', t)
    msg = m[-1] if m else ''
    if not msg:
        rows = [x.strip() for x in t.splitlines() if x.strip()]
        msg = rows[-1][:200] if rows else ''
    low = msg.lower()
    if 'no any decoder can resolve' in low:
        return '无法识别或解密失败（不是受支持的加密格式，或密钥不匹配）'
    if 'magic header' in low:
        return '文件头不匹配（文件损坏或不是该格式）'
    if 'qmc' in low and ('key' in low or '密钥' in msg):
        return 'QQ 音乐解密失败（新版 mflac/mgg 需要客户端密钥，无法离线解）'
    return msg


def um_decrypt(inp, outdir):
    """调 um（unlock-music CLI）解密；返回 (输出路径 or None, 错误说明)。"""
    os.makedirs(outdir, exist_ok=True)
    try:
        p = subprocess.run([UM, '-o', outdir, '--overwrite', '-i', inp],
                           capture_output=True, text=True, timeout=3600)
    except FileNotFoundError:
        return None, '解密组件未安装（先把 um 下载成可执行文件并放进 PATH 或 UM_BIN）'
    except Exception as e:
        return None, '解密组件运行失败：%s' % e
    got = []
    for root, _, fs in os.walk(outdir):
        for f in fs:
            fp = os.path.join(root, f)
            if os.path.isfile(fp) and os.path.getsize(fp) > 0:
                got.append(fp)
    if got:
        got.sort(key=lambda x: -os.path.getsize(x))
        return got[0], ''
    raw = (p.stdout or '') + '\n' + (p.stderr or '')
    return None, _um_msg(raw) or ('解密失败（exit %s）' % p.returncode)


def sniff_audio_ext(path, cur):
    """文件头兜底识别：URL 没扩展名或扩展名不对时按魔数判断。"""
    try:
        with open(path, 'rb') as f:
            h = f.read(16)
    except Exception:
        return cur
    if h[:8] == b'CTENFDAM':
        return 'ncm'
    if h[:10] == b'yeelion-ku':
        return 'kwm'
    if h == KGM_MAGIC:
        return 'kgm'
    if h == VPR_MAGIC:
        return 'vpr'
    return cur


def format_info(path):
    """ffprobe 读容器名与时长 -> (format_name, duration)"""
    try:
        r = _run(['ffprobe', '-v', 'error', '-show_entries', 'format=format_name,duration',
                  '-of', 'default=nw=1', path], timeout=180)
    except Exception:
        return '', 0.0
    if r.returncode != 0:
        return '', 0.0
    d = {}
    for ln in (r.stdout or '').splitlines():
        if '=' in ln:
            k, v = ln.split('=', 1)
            d[k.strip()] = v.strip()
    try:
        return d.get('format_name', ''), float(d.get('duration') or 0)
    except Exception:
        return d.get('format_name', ''), 0.0


def audio_flow():
    wd = tempfile.mkdtemp()
    # 源文件名要保留（QQ 的 mflac/mgg 靠文件名里的歌曲 mid 推导密钥）
    base = re.split(r'[?#]', SRC, 1)[0].rsplit('/', 1)[-1]
    try:
        from urllib.parse import unquote
        base = unquote(base)
    except Exception:
        pass
    base = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', base)[:120].strip()
    ext = SRC_EXT
    if ext not in ENC_EXTS and ext not in PLAIN_AUDIO_EXTS:
        stem = re.sub(r'\.[A-Za-z0-9]{1,8}$', '', base) or 'in'
        ext = ''
    else:
        stem = base[:-(len(ext) + 1)] if base.lower().endswith('.' + ext) else base
        stem = stem or 'in'
    inp = os.path.join(wd, stem + ('.' + ext if ext else ''))
    print('audio src ext=%s file=%s' % (ext or '?', os.path.basename(inp)))
    try:
        dl = download_to(SRC, inp)
    except Exception as e:
        fail('源下载失败：%s' % e)
    print('downloaded %d bytes' % dl)

    sn = sniff_audio_ext(inp, ext)
    if sn != ext and sn in ENC_EXTS:
        inp2 = os.path.join(wd, stem + '.' + sn)
        os.rename(inp, inp2)
        inp, ext = inp2, sn
        print('sniff -> %s' % os.path.basename(inp))

    dec = inp
    if ext in ENC_EXTS:
        dec, why = um_decrypt(inp, os.path.join(wd, 'dec'))
        if not dec:
            fail('解密失败（%s）：%s' % (ext, why))
        print('decrypted -> %s (%d bytes)' % (os.path.basename(dec), os.path.getsize(dec)))

    codec = audio_codec([], dec)
    src_dur = duration_of(dec, [])
    print('decoded codec=%s dur=%.1fs' % (codec or '?', src_dur))
    if not codec:
        fail('解密后的文件不是可识别的音频（密钥不对或文件损坏）')

    mode = 'copy'
    if codec == 'mp3':
        # 源本身是 mp3：解密后原样直通，不二次压缩
        shutil.copyfile(dec, OUT)
    else:
        mode = 'lame'
        base_cmd = ['ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning', '-i', dec,
                    '-map', '0:a:0', '-c:a', 'libmp3lame', '-b:a', MP3BR,
                    '-id3v2_version', '3', '-map_metadata', '0']
        # 先试把内嵌封面当 attached_pic 带进 mp3；失败退回纯音频
        cmd = base_cmd + ['-map', '0:v:0?', '-c:v', 'copy', '-disposition:v:0', 'attached_pic',
                          '-f', 'mp3', OUT]
        rc, tail = run_ffmpeg(cmd)
        if rc != 0 or not os.path.exists(OUT) or os.path.getsize(OUT) <= 0:
            print('带封面封装失败 rc=%s，退回纯音频' % rc)
            try:
                if os.path.exists(OUT):
                    os.remove(OUT)
            except Exception:
                pass
            cmd = base_cmd + ['-f', 'mp3', OUT]
            rc, tail = run_ffmpeg(cmd)
        if rc != 0 or not os.path.exists(OUT) or os.path.getsize(OUT) <= 0:
            fail('mp3 转码失败（rc=%s）：%s' % (rc, tail or '未知错误'))

    size = os.path.getsize(OUT) if os.path.exists(OUT) else 0
    if size <= 0:
        fail('没有产出')
    fname, out_dur = format_info(OUT)
    if 'mp3' not in fname or out_dur <= 0:
        fail('产物不是完整的 mp3（ffprobe 读到：%s）' % (fname or '空'))
    info = {'ok': True, 'kind': 'audio', 'size': size, 'dur': round(out_dur, 1),
            'src_dur': round(src_dur, 1), 'src_fmt': ext, 'codec': codec,
            'mp3br': MP3BR, 'mode': mode}
    with open('result.json', 'w', encoding='utf-8') as f:
        json.dump(info, f, ensure_ascii=False)
    print('OK %s' % json.dumps(info, ensure_ascii=False))


if IS_AUDIO:
    audio_flow()
    sys.exit(0)

# 只有 HLS 才需要绕扩展名白名单；mp4 直链带这些选项会让 ffmpeg 报 "Option not found"
IS_HLS = ('.m3u8' in SRC.lower()) or ('/hls/' in SRC.lower()) or ('.m3u' in SRC.lower())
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
    loc = localize()
    if loc:
        hh = probe(['-allowed_extensions', 'ALL'], loc, 'height')
        h = int(hh) if hh.isdigit() else 0
        use_src, use_ext = loc, []
        print('localize probe h=%s' % h)
    else:
        print('本地化也拿不到，直接按原链转')

src_dur = duration_of(use_src, use_ext)
print('src duration=%s' % src_dur)

# 原音直通只在源音轨本来就是 mp4 能装的编码（aac）时才用，否则自动退回 aac 重编码
if ACODEC == 'copy':
    ac_src = audio_codec(use_ext, use_src)
    print('src audio codec=%s' % (ac_src or '(无音轨)'))
    if ac_src and ac_src not in ('aac',):
        print('源音轨是 %s，mp4 装不了 copy，自动改回 aac 重编码' % ac_src)
        ACODEC = 'aac'

# 分辨率按目标高度缩：源高 > 目标才缩；RES=0 表示保持源分辨率
args = []
if RES > 0 and (h > RES or h == 0):
    args += ['-vf', 'scale=-2:%d:flags=bicubic' % RES]

print('params: crf=%s fps=%s res=%s abr=%s ac=%s acodec=%s preset=%s'
      % (CRF, FPS, RES or '源', ABR, AC, ACODEC, PRESET))
cmd = build(args, use_ext, use_src)
print('cmd:', ' '.join(cmd))
rc, tail = run_ffmpeg(cmd)
if rc != 0 or not os.path.exists(OUT) or os.path.getsize(OUT) <= 0:
    print('first try rc=%s' % rc)
    loc = localize()
    if loc:
        src_dur = src_dur or duration_of(loc, ['-allowed_extensions', 'ALL'])
        cmd = build(args, [], loc)
        print('retry cmd:', ' '.join(cmd))
        rc, tail = run_ffmpeg(cmd)
    else:
        print('没法本地化重试')

# ---------------- 出件检查 ----------------
# 不设体积/时长门槛（短视频几 MB 正常），但 ffmpeg 自己报错、或容器读不出来都算失败
if rc != 0:
    fail('ffmpeg 转码失败（rc=%s）：%s' % (rc, tail or '源拉不全/源已失效/需要鉴权'))
if not os.path.exists(OUT) or os.path.getsize(OUT) <= 0:
    fail('没有产出（源可能已失效、需要鉴权，或分片全失败）')

size = os.path.getsize(OUT)
out_dur = duration_of(OUT, [])          # 只用来记录 + 确认容器能读（不是时长门槛）
if out_dur <= 0:
    fail('产物容器不完整（ffprobe 读不出时长），已丢弃')
pretty = '%.2f MB' % (size / 1048576.0)
print('out=%s size=%d bytes (%s) dur=%.1fs' % (OUT, size, pretty, out_dur))

info = {'ok': True, 'size': size, 'dur': round(out_dur, 1), 'src_dur': round(src_dur, 1),
        'crf': CRF, 'fps': FPS, 'res': RES, 'abr': ABR, 'ac': AC, 'acodec': ACODEC, 'preset': PRESET}
with open('result.json', 'w', encoding='utf-8') as f:
    json.dump(info, f, ensure_ascii=False)
print('OK %s' % json.dumps(info, ensure_ascii=False))
