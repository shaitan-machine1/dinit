#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Disposable Dinit session, per-user and explicit system control fixtures."""
import os
from pathlib import Path
import select
import socket
import subprocess as sp
import tempfile
import time

BIN = Path(__file__).resolve().parents[1]


def run(binary, *args, env, expect=0):
    result = sp.run([BIN / binary, *args], env=env, capture_output=True, text=True, timeout=12)
    assert result.returncode == expect, (args, result)
    return result.stdout


with tempfile.TemporaryDirectory(prefix='dinit-test-', dir='/tmp') as base:
    root = Path(base)
    defs = root / 'defs'
    defs.mkdir()
    runtime, other, shared = (root / name for name in ('a', 'b', 'user'))
    for path in (runtime, other, shared):
        path.mkdir()
    for name in ('first', 'second', 'user', 'system', 'optional'):
        (defs / name).write_text('type = internal\n')
    env = dict(os.environ, SESSION_RUNTIME_DIR=str(runtime), XDG_RUNTIME_DIR=str(shared),
               DINIT_SOCKET_PATH=str(shared / 'dinitctl'), DINIT_CS_FD='109', SNAPSHOT='original')
    env.pop('XDG_SESSION_ID', None)
    env.pop('WANT_STOP', None)
    (defs / 'first').write_text(f'type = scripted\ncommand = /bin/true\nstop-command = /usr/bin/touch {root}/graph-stopped\n')
    env_other = dict(env, SESSION_RUNTIME_DIR=str(other))
    bad = dict(env, SESSION_RUNTIME_DIR='relative')
    unset = env.copy()
    unset.pop('SESSION_RUNTIME_DIR')
    too_long = root / ('x' * 100)
    too_long.mkdir()
    for invalid in (bad, unset, dict(env, SESSION_RUNTIME_DIR=str(too_long))):
        run('dinitctl', '--session', 'list', env=invalid, expect=1)
        run('dinit', '--session', '-d', defs, 'first', env=invalid, expect=1)
    for forbidden in (('--user',), ('--system',), ('--offline',), ('-p', '/tmp/no-use'), ('--use-passed-cfd',)):
        run('dinitctl', '--session', *forbidden, 'list', env=env, expect=1)
    for forbidden in (('--user',), ('--system-mgr',), ('--container',), ('--auto-recovery',), ('-p', '/tmp/no-use')):
        run('dinit', '--session', *forbidden, '-d', defs, 'first', env=env, expect=1)
    run('dinit', '--on-exit', '/bin/true', env=env, expect=1)
    run('dinit', '--session', '-d', defs, '--on-exit', './relative', env=env, expect=1)

    # The script sees the startup environment, no arguments and no passed FD.
    hook = root / 'hook'
    hook.write_text(f'''#!/bin/sh
set -eu
[ "$#" = 0 ] && [ "$SNAPSHOT" = original ]
[ ! -e /proc/self/fd/109 ]
[ ! -S "$SESSION_RUNTIME_DIR/dinitctl" ]
[ "${{WANT_STOP:-}}" != yes ] || [ -f {root}/graph-stopped ]
printf 'hook\\n' >> {root}/hook-ran
''')
    hook.chmod(0o700)
    hooks = root / 'hook-ran'
    processes = []

    def start(scope, service, e, *opts):
        reader, writer = os.pipe()
        with open('/dev/null', 'rb') as fd:
            os.dup2(fd.fileno(), 109, inheritable=True)
            try:
                proc = sp.Popen([BIN / 'dinit', scope, '-d', defs, '--ready-fd', str(writer), *opts, service],
                                env=e, pass_fds=(writer, 109), stdout=sp.DEVNULL)
                processes.append(proc)
            finally:
                os.close(writer)
                os.close(109)
        try:
            assert select.select([reader], [], [], 6)[0], proc.args
            assert os.read(reader, 4096).endswith(b'\0'), proc.args
        finally:
            os.close(reader)
        return proc

    try:
        user = start('--user', 'user', env)
        system_path = str(root / 'system-control')
        system = start('--system', 'system', env, '-p', system_path)
        first = start('--session', 'first', dict(env, WANT_STOP='yes'), '--on-exit', hook)
        second = start('--session', 'second', env_other)
        assert 'first' in run('dinitctl', '--session', 'list', env=env)
        assert 'second' in run('dinitctl', '--session', 'list', env=env_other)
        assert 'user' in run('dinitctl', '--user', 'list', env=env)
        assert 'system' in run('dinitctl', '-p', system_path, 'list', env=env)
        run('dinitctl', '--session', 'is-started', 'first', env=env)
        run('dinitctl', '--session', 'setenv', 'SNAPSHOT=mutable', env=env)
        run('dinitctl', '--session', 'shutdown', env=env)
        assert first.wait(timeout=6) == 0 and hooks.read_text() == 'hook\n'
        run('dinitctl', '--session', 'list', env=env, expect=1)  # no fallback to the user manager
        assert all(proc.poll() is None for proc in (user, second, system))

        # User restart after kill must be able to remove the old socket.
        user.kill()
        user.wait(timeout=5)
        assert (shared / 'dinitctl').is_socket()
        user = start('--user', 'user', env)
        assert 'user' in run('dinitctl', '--user', 'list', env=env)

        # No bind: an active unrelated listener is preserved on startup error.
        active_hook = root / 'active-hook'
        active_hook.write_text(f'#!/bin/sh\n[ -S "${{SESSION_RUNTIME_DIR}}/dinitctl" ] && touch {root}/active-ran\n')
        active_hook.chmod(0o700)
        with socket.socket(socket.AF_UNIX) as active:
            active.bind(str(runtime / 'dinitctl'))
            active.listen()
            run('dinit', '--session', '-d', defs, '--on-exit', active_hook, 'first', env=env, expect=1)
            assert (root / 'active-ran').exists() and (runtime / 'dinitctl').is_socket()
        (runtime / 'dinitctl').unlink()

        # Fail after bind, before graph startup, retaining the original error.
        run('dinit', '--session', '-d', defs, '--on-exit', hook, '-e', root / 'missing', 'first', env=env, expect=1)
        assert hooks.read_text() == 'hook\nhook\n'
        assert not (runtime / 'dinitctl').exists()

        # Exit must not unlink a replacement entry after the socket was bound.
        first = start('--session', 'first', env)
        (runtime / 'dinitctl').unlink()
        (runtime / 'dinitctl').write_text('replacement')
        first.terminate()
        assert first.wait(timeout=6) == 0
        assert (runtime / 'dinitctl').read_text() == 'replacement'
        (runtime / 'dinitctl').unlink()

        first = start('--session', 'first', env, '--on-exit', '/bin/false')
        first.terminate()
        assert first.wait(timeout=6) == 1
        timeout = root / 'timeout'
        timeout.write_text('#!/bin/sh\nexec sleep 60\n')
        timeout.chmod(0o700)
        first = start('--session', 'first', env, '--on-exit', timeout)
        now = time.monotonic()
        first.terminate()
        assert first.wait(timeout=8) == 1 and 4 <= time.monotonic() - now < 8

        # Offline edits must select only the supplied graph directories.
        edits = root / 'edits'
        edits.mkdir()
        (edits / 'boot').write_text('type = internal\nwaits-for.d = boot.d\n')
        (edits / 'boot.d').mkdir()
        run('dinitctl', '--user', '--offline', '-d', edits, '-d', defs, 'enable', 'optional', env=env)
        assert (edits / 'boot.d/optional').is_symlink()
        run('dinitctl', '--user', '--offline', '-d', edits, '-d', defs, 'disable', 'optional', env=env)
        assert not (edits / 'boot.d/optional').is_symlink()
    finally:
        for proc in reversed(processes):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=8)
                except sp.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)

print('Dinit session scope, isolated coexistence, stale socket and hook regressions passed')
