#!/usr/bin/env python3
"""Bounded local health recovery. Observe-only unless --apply is supplied."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import tempfile
import time
import urllib.request


def decide(snapshot, previous, now, limits):
    state = dict(previous)
    if state.get('boot_id') != snapshot['boot_id']:
        state = {'boot_id': snapshot['boot_id']}
    if state.get('pid') != snapshot['pid']:
        state.update(pid=snapshot['pid'], rpc_failures=0, pool_failures=0,
                     memory_failures=0, payout_rpc_wait_since=None)
    active = snapshot['unit_state'] in ('active', 'failed')
    state['rpc_failures'] = state.get('rpc_failures', 0) + 1 if active and not snapshot['rpc_ok'] else 0
    state['pool_failures'] = state.get('pool_failures', 0) + 1 if active and snapshot['rpc_ok'] and not snapshot['pool_ok'] else 0
    high = snapshot['anonymous_bytes'] is not None and snapshot['anonymous_bytes'] >= limits['memory_bytes']
    state['memory_failures'] = state.get('memory_failures', 0) + 1 if active and high else 0
    if active and not snapshot['rpc_ok'] and snapshot.get('payout_busy'):
        if state.get('payout_rpc_wait_since') is None:
            state['payout_rpc_wait_since'] = now
    else:
        state['payout_rpc_wait_since'] = None
    history = [t for t in state.get('restarts', []) if now - limits['window_seconds'] < t <= now]
    state['restarts'] = history
    action, reason = None, 'healthy'
    if not active:
        return state, None, 'daemon stopped or transitioning; systemd owns recovery'
    if snapshot['pid'] and not snapshot['rpc_ok'] and snapshot['pid_age_seconds'] < limits['startup_seconds']:
        return state, None, 'daemon startup grace'
    if state.get('resume_pool') and snapshot['rpc_ok']:
        return state, 'resume_pool', 'resume pool after daemon recovery'
    if state['memory_failures'] >= limits['failures']:
        action, reason = 'daemon', 'sustained daemon anonymous memory limit'
    elif state['rpc_failures'] >= limits['failures']:
        action, reason = 'daemon', 'repeated RPC probe failures'
    elif state['pool_failures'] >= limits['failures']:
        action, reason = 'pool', 'repeated local pool HTTP probe failures'
    if action:
        if action == 'daemon' and snapshot['rpc_ok'] and snapshot.get('payout_busy'):
            return state, None, 'defer proactive restart while a recent payout is running'
        # Wallet sends can hold Core locks longer than the RPC health timeout.
        if (action == 'daemon' and state.get('payout_rpc_wait_since') is not None
                and now - state['payout_rpc_wait_since'] < 300):
            return state, None, 'bounded payout RPC grace before daemon recovery'
        if now - state.get('last_restart', 0) < limits['cooldown_seconds']:
            return state, None, 'restart cooldown'
        if len(history) >= limits['max_restarts']:
            return state, None, 'restart budget exhausted; manual investigation required'
    elif not snapshot['rpc_ok'] or not snapshot['pool_ok'] or high:
        reason = 'failure observed; awaiting consecutive checks'
    return state, action, reason


def command(args, timeout=8):
    return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True, timeout=timeout, check=True).stdout


def snapshot(config):
    values = command(['systemctl', 'show', config['daemon_unit'],
                      '-p', 'MainPID', '-p', 'ActiveState'])
    unit = dict(line.split('=', 1) for line in values.splitlines() if '=' in line)
    pid = int(unit.get('MainPID', '0'))
    anonymous = None
    age = 0
    if pid:
        try:
            status = dict(line.split(':', 1) for line in Path(f'/proc/{pid}/status').read_text().splitlines() if ':' in line)
            anonymous = int(status['RssAnon'].split()[0]) * 1024
            fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
            age = max(0, float(Path('/proc/uptime').read_text().split()[0]) - int(fields[19]) / os.sysconf('SC_CLK_TCK'))
        except (OSError, ValueError, KeyError, IndexError):
            pass
    rpc_ok = False
    pool_ok = False
    stratum_ok = False
    payout_busy = False
    if config.get('database'):
        try:
            uri = Path(config['database']).as_uri() + '?mode=ro'
            with sqlite3.connect(uri, uri=True, timeout=1) as database:
                now_ms = int(time.time() * 1000)
                payout_busy = database.execute(
                    "SELECT 1 FROM process_locks WHERE (lock_name='payout_worker' OR lock_name LIKE 'payout_run_%') "
                    "AND locked_at>? AND (expires_at IS NULL OR expires_at>?) LIMIT 1",
                    (now_ms - 600000, now_ms)).fetchone() is not None
        except (OSError, ValueError, sqlite3.Error):
            payout_busy = True
    try:
        height = json.loads(command(config['cli'] + ['getblockcount']))
        rpc_ok = type(height) is int and height >= 0
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(config['stats_url'], timeout=5) as response:
            data = json.loads(response.read(65536))
            pool_ok = type(data.get('currentHeight')) is int and data['currentHeight'] > 0
    except (OSError, ValueError, AttributeError):
        pass
    try:
        with socket.create_connection((config.get('stratum_host', '127.0.0.1'),
                                       config.get('stratum_port', 3032)), timeout=3) as connection:
            connection.sendall(b'{"id":1,"method":"mining.subscribe","params":["healthcheck"]}\n')
            deadline = time.monotonic() + 3
            buffer = b''
            while len(buffer) < 4096 and time.monotonic() < deadline:
                connection.settimeout(max(0.01, deadline - time.monotonic()))
                chunk = connection.recv(4096 - len(buffer))
                if not chunk:
                    break
                buffer += chunk
                while b'\n' in buffer:
                    line, buffer = buffer.split(b'\n', 1)
                    message = json.loads(line)
                    if message.get('id') == 1 and isinstance(message.get('result'), list) and not message.get('error'):
                        stratum_ok = True
                if stratum_ok:
                    break
    except (OSError, ValueError, AttributeError):
        pass
    return dict(pid=pid, unit_state=unit.get('ActiveState'), anonymous_bytes=anonymous,
                pid_age_seconds=age, rpc_ok=rpc_ok, pool_ok=pool_ok and stratum_ok,
                stratum_ok=stratum_ok,
                payout_busy=payout_busy,
                boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip())


def save_state(path, state):
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix='.watchdog-')
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(state, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def recover(action, config):
    pm2 = ['runuser', '-u', config['pool_user'], '--', 'env',
           'PM2_HOME=' + config['pm2_home'], config['pm2_binary']]
    if action == 'daemon':
        command(pm2 + ['stop', config['pool_app']], timeout=20)
        command(['systemctl', 'restart', '--no-block', config['daemon_unit']])
    else:
        command(pm2 + ['restart', config['pool_app']], timeout=20)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--state-dir', default='/var/lib/hemp0x-pool-watchdog')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    config_path = Path(args.config)
    if args.apply:
        info = config_path.stat()
        if os.geteuid() != 0 or info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError('Apply requires root and a root-owned, non-writable configuration')
    config = json.loads(config_path.read_text())
    limits = dict(memory_bytes=7 * 1024**3, failures=3, startup_seconds=900,
                  cooldown_seconds=900, window_seconds=21600, max_restarts=6)
    state_dir = Path(args.state_dir)
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.apply:
        info = state_dir.stat()
        if info.st_uid != 0 or info.st_mode & 0o077:
            raise RuntimeError('State directory must be root-owned and private')
    with open(state_dir / 'lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        path = state_dir / 'state.json'
        try:
            previous = json.loads(path.read_text())
            if not isinstance(previous, dict):
                raise ValueError('Invalid watchdog state')
        except FileNotFoundError:
            previous = {}
        # Invalid existing state fails closed instead of forgetting the restart budget.
        now = time.time()
        observed = snapshot(config)
        state, action, reason = decide(observed, previous, now, limits)
        print(json.dumps(dict(snapshot=observed, action=action, reason=reason,
                              apply=args.apply)), flush=True)
        if not args.apply:
            return
        if action and action != 'resume_pool':
            state['last_restart'] = now
            state['restarts'].append(now)
            state.update(rpc_failures=0, pool_failures=0, memory_failures=0)
            if action == 'daemon':
                state['resume_pool'] = True
        save_state(path, state)
        if action:
            recover(action, config)
            if action == 'resume_pool':
                state['resume_pool'] = False
                state['pool_failures'] = 0
                save_state(path, state)


if __name__ == '__main__':
    main()
