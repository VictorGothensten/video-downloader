import os
import uuid
import threading
import subprocess
import json
import time
import glob as globmod

from flask import Flask, render_template, request, jsonify, send_file

app = Flask(__name__)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(BASE_DIR, 'downloads')
COOKIE_FILE = os.path.join(BASE_DIR, 'cookies.txt')
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

import pathlib
import shutil
import sqlite3
import sys
import tempfile
import argparse

YT_DLP = shutil.which('yt-dlp') or '/opt/homebrew/bin/yt-dlp'

# In-memory task tracker
tasks = {}


def cleanup_old_files():
    cutoff = time.time() - 3600
    for f in globmod.glob(os.path.join(DOWNLOAD_DIR, '*')):
        try:
            if os.path.getmtime(f) < cutoff:
                os.remove(f)
        except OSError:
            pass


# Chromium-based browsers: name -> (macOS data dir, macOS keychain name, Windows data dir).
# macOS dirs are relative to ~/Library/Application Support.
CHROMIUM_BROWSERS = {
    'Chrome': ('Google/Chrome', 'Chrome', r'%LOCALAPPDATA%\Google\Chrome\User Data'),
    'Chrome Beta': ('Google/Chrome Beta', 'Chrome', r'%LOCALAPPDATA%\Google\Chrome Beta\User Data'),
    'Chrome Canary': ('Google/Chrome Canary', 'Chrome', r'%LOCALAPPDATA%\Google\Chrome SxS\User Data'),
    'Chromium': ('Chromium', 'Chromium', r'%LOCALAPPDATA%\Chromium\User Data'),
    'Brave': ('BraveSoftware/Brave-Browser', 'Brave', r'%LOCALAPPDATA%\BraveSoftware\Brave-Browser\User Data'),
    'Edge': ('Microsoft Edge', 'Microsoft Edge', r'%LOCALAPPDATA%\Microsoft\Edge\User Data'),
    'Vivaldi': ('Vivaldi', 'Vivaldi', r'%LOCALAPPDATA%\Vivaldi\User Data'),
    'Opera': ('com.operasoftware.Opera', 'Opera', r'%APPDATA%\Opera Software\Opera Stable'),
    'Opera GX': ('com.operasoftware.OperaGX', 'Opera', r'%APPDATA%\Opera Software\Opera GX Stable'),
    'Arc': ('Arc/User Data', 'Arc', None),
    'Dia': ('Dia/User Data', 'Dia', None),
    'Comet': ('Comet', 'Comet', r'%LOCALAPPDATA%\Perplexity\Comet\User Data'),
    'Whale': ('Naver/Whale', 'Whale', r'%LOCALAPPDATA%\Naver\Naver Whale\User Data'),
}

# state: pending | ok | blocked | failed | none
cookie_status = {'state': 'pending', 'browser': None}
cookie_lock = threading.Lock()


def browser_data_dir(name):
    mac_dir, _, win_dir = CHROMIUM_BROWSERS[name]
    if sys.platform == 'darwin':
        return os.path.join(os.path.expanduser('~/Library/Application Support'), mac_dir)
    if sys.platform == 'win32' and win_dir:
        return os.path.expandvars(win_dir)
    return None


def inspect_cookie_db(path):
    """Return (row count, has YouTube login). Names are not encrypted, so this needs no keychain access."""
    uri = pathlib.Path(path).as_uri() + '?mode=ro&immutable=1'
    db = sqlite3.connect(uri, uri=True)
    try:
        rows = db.execute('SELECT COUNT(*) FROM cookies').fetchone()[0]
        login = db.execute(
            "SELECT COUNT(*) FROM cookies WHERE host_key = '.youtube.com' AND name = 'LOGIN_INFO'"
        ).fetchone()[0]
        return rows, bool(login)
    finally:
        db.close()


def find_browser_profiles():
    """Find the best profile per installed browser, best browser first.

    Profiles signed in to YouTube win, then the most recently used.
    Returns (candidates, names of browsers the OS would not let us read).
    """
    candidates, blocked = [], []
    for name in CHROMIUM_BROWSERS:
        base = browser_data_dir(name)
        if not base or not os.path.isdir(base):
            continue
        profiles = []
        try:
            for profile in [base] + [os.path.join(base, d) for d in os.listdir(base)]:
                for db in (os.path.join(profile, 'Network', 'Cookies'), os.path.join(profile, 'Cookies')):
                    if not os.path.isfile(db):
                        continue
                    try:
                        rows, login = inspect_cookie_db(db)
                    except sqlite3.Error:
                        rows, login = None, False  # Locked or unreadable: still worth a try
                    if rows != 0:
                        profiles.append({
                            'browser': name, 'base': base, 'profile': profile,
                            'rows': rows, 'rank': (login, os.path.getmtime(db)),
                        })
                    break
        except PermissionError:
            blocked.append(name)
            continue
        if profiles:
            candidates.append(max(profiles, key=lambda p: p['rank']))
    candidates.sort(key=lambda p: p['rank'], reverse=True)
    return candidates, blocked


def extract_cookies(candidate):
    """Decrypt a profile's cookies with yt-dlp, also for browsers its CLI has no name for."""
    from yt_dlp import cookies as ytc

    settings = {
        'browser_dir': candidate['base'],
        'keyring_name': CHROMIUM_BROWSERS[candidate['browser']][1],
        'supports_profiles': candidate['profile'] != candidate['base'],
    }
    original = ytc._get_chromium_based_browser_settings
    ytc._get_chromium_based_browser_settings = lambda _name: dict(settings)
    try:
        return ytc.extract_cookies_from_browser('chrome', candidate['profile'])
    finally:
        ytc._get_chromium_based_browser_settings = original


def save_cookies(jar):
    """Replace the cookie file in one step, readable only by the current user."""
    fd, tmp = tempfile.mkstemp(dir=BASE_DIR, prefix='cookies-')
    os.close(fd)
    try:
        jar.save(tmp)
        os.replace(tmp, COOKIE_FILE)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def refresh_cookies():
    """Export cookies from the best Chromium-based browser found. Returns the new status."""
    with cookie_lock:
        candidates, blocked = find_browser_profiles()
        for candidate in candidates:
            try:
                jar = extract_cookies(candidate)
            except PermissionError:
                blocked.append(candidate['browser'])
                continue
            except Exception as e:
                print(f"  Could not read cookies from {candidate['browser']}: {e}", flush=True)
                continue
            # When decryption fails only a few unencrypted cookies come through
            if len(jar) == 0 or len(jar) * 2 < (candidate['rows'] or 0):
                print(f"  Could not decrypt cookies from {candidate['browser']}.", flush=True)
                continue
            save_cookies(jar)
            cookie_status.update(state='ok', browser=candidate['browser'])
            break
        else:
            if blocked:
                cookie_status.update(state='blocked', browser=', '.join(blocked))
            elif candidates:
                cookie_status.update(state='failed', browser=', '.join(c['browser'] for c in candidates))
            else:
                cookie_status.update(state='none', browser=None)
        print(f"  Cookies: {cookie_status['state']} ({cookie_status['browser']})", flush=True)
        return dict(cookie_status)


def estimate_size(tbr, duration):
    if tbr and duration:
        return int((tbr * 1000 / 8) * duration)
    return None


def format_selector_string(height):
    return f'bestvideo[height<={height}]+bestaudio/best[height<={height}]/best'


def run_ytdlp_json(url):
    """Use the Homebrew yt-dlp CLI to extract info as JSON."""
    cmd = [
        YT_DLP,
        '--dump-json',
        '--no-download',
        '--cookies', COOKIE_FILE,
        url,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or 'yt-dlp failed')
    return json.loads(result.stdout)


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/api/info', methods=['POST'])
def video_info():
    cleanup_old_files()

    url = request.json.get('url', '').strip()
    if not url:
        return jsonify({'error': 'No URL provided'}), 400

    try:
        info = run_ytdlp_json(url)
    except Exception as e:
        return jsonify({'error': str(e)}), 400

    duration = info.get('duration', 0) or 0
    title = info.get('title', 'Unknown')
    thumbnail = info.get('thumbnail', '')

    raw_formats = info.get('formats', [])

    # Find best audio track size
    best_audio_size = 0
    for f in raw_formats:
        if f.get('acodec', 'none') != 'none' and f.get('vcodec', 'none') == 'none':
            size = f.get('filesize') or f.get('filesize_approx') or estimate_size(f.get('tbr'), duration)
            if size and size > best_audio_size:
                best_audio_size = size

    # Group by resolution tiers
    tiers = {}
    for f in raw_formats:
        height = f.get('height')
        if not height or f.get('vcodec', 'none') == 'none':
            continue

        size = f.get('filesize') or f.get('filesize_approx') or estimate_size(f.get('tbr'), duration)
        if f.get('acodec', 'none') == 'none' and size:
            size += best_audio_size

        if height >= 2160:
            tier = 2160
        elif height >= 1440:
            tier = 1440
        elif height >= 1080:
            tier = 1080
        elif height >= 720:
            tier = 720
        elif height >= 480:
            tier = 480
        else:
            tier = 360

        if tier not in tiers or (size and (not tiers[tier]['filesize'] or size > tiers[tier]['filesize'])):
            tiers[tier] = {
                'height': tier,
                'label': f'{tier}p',
                'filesize': size,
                'ext': 'mp4',
                'format_string': format_selector_string(tier),
            }

    formats = sorted(tiers.values(), key=lambda x: x['height'], reverse=True)

    best_size = formats[0]['filesize'] if formats and formats[0]['filesize'] else None

    compression_options = []
    if best_size:
        compression_options = [
            {'label': 'High Quality', 'crf': 23, 'estimated_size': int(best_size * 0.55)},
            {'label': 'Medium Quality', 'crf': 28, 'estimated_size': int(best_size * 0.30)},
            {'label': 'Compact', 'crf': 33, 'estimated_size': int(best_size * 0.15)},
        ]

    return jsonify({
        'title': title,
        'thumbnail': thumbnail,
        'duration': duration,
        'formats': formats,
        'compression_options': compression_options,
    })


def run_ffmpeg_with_progress(task_id, cmd, duration_secs):
    full_cmd = cmd[:-1] + ['-progress', 'pipe:1', '-nostats'] + [cmd[-1]]
    proc = subprocess.Popen(
        full_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    for line in proc.stdout:
        line = line.strip()
        if line.startswith('out_time_us='):
            try:
                us = int(line.split('=')[1])
                if duration_secs > 0:
                    pct = min(us / (duration_secs * 1_000_000), 1.0)
                    tasks[task_id]['progress'] = 50 + int(pct * 45)
            except (ValueError, IndexError):
                pass
    proc.wait()
    return proc.returncode


def download_worker(task_id, data):
    url = data['url']
    format_string = data.get('format_string', 'best[ext=mp4]/best/bestvideo+bestaudio')
    compress = data.get('compress', False)
    crf = data.get('crf', 28)
    audio_only = data.get('audio_only', False)

    output_template = os.path.join(DOWNLOAD_DIR, f'{task_id}_%(title).80s.%(ext)s')

    if audio_only:
        cmd = [
            YT_DLP,
            '-f', 'bestaudio/best',
            '-x',
            '--audio-format', 'mp3',
            '--audio-quality', '0',
            '-o', output_template,
            '--cookies', COOKIE_FILE,
            '--newline',
            url,
        ]
    else:
        cmd = [
            YT_DLP,
            '-f', format_string,
            '-S', 'res,vcodec:h264,acodec:aac',
            '-o', output_template,
            '--merge-output-format', 'mp4',
            '--cookies', COOKIE_FILE,
            '--newline',
            url,
        ]

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        for line in proc.stdout:
            line = line.strip()
            if '[download]' in line and '%' in line:
                try:
                    pct_str = line.split('%')[0].split()[-1]
                    pct = float(pct_str)
                    max_pct = 50 if compress else 95
                    tasks[task_id]['progress'] = int((pct / 100) * max_pct)
                except (ValueError, IndexError):
                    pass

        stderr_output = proc.stderr.read()
        proc.wait()

        if proc.returncode != 0:
            raise RuntimeError(stderr_output.strip() or 'Download failed')

        # Find the downloaded file
        matches = globmod.glob(os.path.join(DOWNLOAD_DIR, f'{task_id}_*'))
        if not matches:
            raise FileNotFoundError('Downloaded file not found')
        downloaded_file = matches[0]

        duration = data.get('duration', 0) or 0

        # Get clean title from filename
        basename = os.path.basename(downloaded_file)
        clean_title = basename.split('_', 1)[-1]
        clean_title = os.path.splitext(clean_title)[0]

    except Exception as e:
        tasks[task_id].update({'status': 'error', 'error': str(e)})
        return

    # Phase 2: Compress if requested
    if compress:
        tasks[task_id].update({'status': 'compressing', 'progress': 50})
        compressed_file = os.path.join(
            DOWNLOAD_DIR,
            f'{task_id}_compressed_{os.path.basename(downloaded_file).split("_", 1)[-1]}'
        )
        cmd = [
            'ffmpeg', '-i', downloaded_file,
            '-c:v', 'libx264', '-crf', str(crf),
            '-preset', 'medium',
            '-c:a', 'aac', '-b:a', '128k',
            '-movflags', '+faststart',
            '-y', compressed_file,
        ]
        rc = run_ffmpeg_with_progress(task_id, cmd, duration)
        if rc != 0:
            tasks[task_id].update({'status': 'error', 'error': 'Compression failed'})
            return

        try:
            os.remove(downloaded_file)
        except OSError:
            pass
        downloaded_file = compressed_file

    ext = os.path.splitext(downloaded_file)[1]
    suffix = ' (compressed)' if compress else ''
    clean_filename = f'{clean_title}{suffix}{ext}'

    tasks[task_id].update({
        'status': 'done',
        'progress': 100,
        'filename': clean_filename,
        'filepath': downloaded_file,
        'filesize': os.path.getsize(downloaded_file),
    })


@app.route('/api/download', methods=['POST'])
def start_download():
    data = request.json
    url = data.get('url', '').strip()
    if not url:
        return jsonify({'error': 'No URL provided'}), 400

    task_id = str(uuid.uuid4())[:8]
    tasks[task_id] = {
        'status': 'downloading',
        'progress': 0,
        'filename': None,
        'filepath': None,
        'error': None,
    }

    thread = threading.Thread(target=download_worker, args=(task_id, data), daemon=True)
    thread.start()

    return jsonify({'task_id': task_id})


@app.route('/api/status/<task_id>')
def task_status(task_id):
    task = tasks.get(task_id)
    if not task:
        return jsonify({'status': 'not_found'}), 404
    return jsonify(task)


@app.route('/api/file/<task_id>')
def get_file(task_id):
    task = tasks.get(task_id)
    if not task or task['status'] != 'done':
        return jsonify({'error': 'Not ready'}), 404
    return send_file(
        task['filepath'],
        as_attachment=True,
        download_name=task['filename'],
    )


@app.route('/api/cookies')
def cookies_status_endpoint():
    return jsonify({**cookie_status, 'platform': sys.platform})


@app.route('/api/refresh-cookies', methods=['POST'])
def refresh_cookies_endpoint():
    """Manually refresh cookies from the browser."""
    try:
        return jsonify({**refresh_cookies(), 'platform': sys.platform})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8080)
    args = parser.parse_args()

    # Refresh cookies in background on startup
    def _startup_cookies():
        try:
            refresh_cookies()
        except Exception as e:
            cookie_status.update(state='failed', browser=None)
            print(f'  Cookie export failed: {e}', flush=True)

    threading.Thread(target=_startup_cookies, daemon=True).start()

    print(f'\n  Video Downloader running at http://127.0.0.1:{args.port}\n')
    app.run(debug=False, host='127.0.0.1', port=args.port)
