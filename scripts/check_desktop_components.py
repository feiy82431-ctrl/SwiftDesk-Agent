"""Supplementary local desktop checks. Never count these as cloud gate passes."""
import sys, os, ctypes, time, json, subprocess, queue, threading, psutil, uuid
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
if __name__ == '__main__':
    os.environ['SWIFTDESK_EVENT_NAMESPACE'] = 'components' + uuid.uuid4().hex
from contextlib import contextmanager
from src.common.paths import get_isolated_env, VENV_PYTHON, ROOT_DIR, CACHE_DIR, LOGS_DIR
from src.common.process_isolation import exclusive_test_desktop
from src.safety.resources import available_mb
from src.safety.desktop_guard import check_desktop_input_safe
from src.safety.kill_switch import is_kill_switch_active, get_stuck_modifiers
from scripts import run_phase3_iter2_gates as g

@contextmanager
def local_server(name):
    assert available_mb() >= 500 and (not is_kill_switch_active())
    q = queue.Queue()
    p = subprocess.Popen([VENV_PYTHON, '-B', str(ROOT_DIR / 'src/mcp' / name)], env=get_isolated_env({'SWIFTDESK_MANAGED': '1'}), cwd=ROOT_DIR, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)

    def read():
        for line in p.stdout:
            q.put(json.loads(line))
        q.put(None)
    th = threading.Thread(target=read, daemon=True)
    th.start()
    n = 0

    def request(method, params=None, notify=False, wait=True):
        nonlocal n
        n += 1
        req = dict(jsonrpc='2.0', method=method, params=params or {})
        if not notify:
            req['id'] = n
        p.stdin.write((json.dumps(req, ensure_ascii=False) + '\n').encode())
        p.stdin.flush()
        if notify:
            return

        def receive():
            while True:
                msg = q.get(timeout=55)
                if msg is None:
                    raise RuntimeError('MCP disconnected')
                if msg.get('id') == req['id']:
                    if 'error' in msg:
                        raise RuntimeError('MCP error ' + str(msg['error'].get('code')))
                    return msg['result']
        return receive() if wait else receive
    try:
        info = request('initialize', dict(protocolVersion='2025-06-18', capabilities={}, clientInfo={'name': 'SwiftDesk Local Validation', 'version': '1.0'}))
        request('notifications/initialized', notify=True)
        yield request
    finally:
        p.stdin.close()
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            if p.poll() is None:
                for c in psutil.Process(p.pid).children(recursive=True):
                    if c.is_running() and c.name().lower() in ('computer-use.exe', 'computer-use-windows-provider.exe', 'python.exe'):
                        c.terminate()
                p.terminate()
            p.wait(3)
        th.join(1)

def ax(cli, **args):
    resp = cli('tools/call', dict(name='AX', arguments=args))
    if resp.get('isError'):
        raise RuntimeError('HCU tool error')
    return '\n'.join((x['text'] for x in resp['content'] if x['type'] == 'text'))
from src.common.process_isolation import monitor_test_desktop
from src.mcp import swiftdesk_core_mcp as core
import re

def safe_start():
    with exclusive_test_desktop():
        result = g.preflight()
        if result['blocked']:
            raise RuntimeError(str(result))

def wait_result(settings=False):
    end = time.monotonic() + 8
    while not is_kill_switch_active() and available_mb() >= 500 and (time.monotonic() < end):
        try:
            value = g._read_gate_control(settings=settings)
            if value is not None:
                return value
        except Exception:
            pass
        time.sleep(0.15)
    raise RuntimeError('No active control')

def calc_parts(cli, names):
    obs = ax(cli, mode='observe', app='CalculatorApp')
    ref = re.findall('^window: "计算器" \\[ref=(w\\d+)\\]', obs, re.M)
    assert len(ref) == 1
    refs = dict(re.findall('button "([^"]{1,12})"(?![^\\n]*\\[disabled=true\\])[^\\n]*?\\[ref=(r\\d+)\\]', obs))
    assert all((n in refs for n in names))
    actions = [dict(type='click', ref=refs[n]) for n in names]
    assert g._read_gate_control() is not None and (not g.get_stuck_modifiers()) and (not is_kill_switch_active())
    reply = cli('tools/call', dict(name='AX', arguments=dict(mode='act', window_ref=ref[0], actions=actions)))
    status = reply['content'][0]['text'].splitlines()[0]
    header = json.loads(status)
    print({k: header.get(k) for k in ('ok', 'code', 'failure_code', 'completed', 'requested', 'input_emitted')}, g._read_gate_control(), flush=True)
    return not reply.get('isError') and header.get('ok') and (header.get('completed') == len(names))
from src.skills.skill_engine import _selected_tab
from src.skills.verified_io import sandbox_text
from src.orchestrator import SwiftDeskOrchestrator
from src.safety.kill_switch import get_signal_trace
from src.common.paths import SANDBOX_DIR
import uiautomation as auto

def snapshot_note(hwnd, path):
    decision = check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=True)
    if not decision.allowed or decision.probe.get('fg_proc', '').lower() != 'notepad.exe':
        return
    tab = _selected_tab(auto.ControlFromHandle(hwnd))
    if not tab or path.stem.casefold() not in tab[1]:
        return
    info = core._focused_document(auto, hwnd, 32768)
    if not info or info[2] != 'RichEditD2DPT':
        return
    return (tab[0], info[0], info[1].rstrip('\r\n'))

def open_note():
    path = sandbox_text(SANDBOX_DIR / ('sd_stop_' + uuid.uuid4().hex[:12] + '.txt'), new=True)
    path.touch(exist_ok=False)
    app = core.tool_app_control('launch', target='记事本', args=str(path))
    assert app.get('ok')
    hwnd = app['window']['hwnd']
    until = time.monotonic() + 6
    while time.monotonic() < until:
        try:
            note = snapshot_note(hwnd, path)
            if note and (not note[2]):
                return (path, hwnd, note)
        except Exception:
            pass
        time.sleep(0.1)
    raise RuntimeError('Unconfirmed test tab')

def close_note(hwnd, path, before, payload):
    view = snapshot_note(hwnd, path)
    assert view and view[:2] == before[:2] and payload.startswith(view[2]) and (not get_stuck_modifiers())
    assert sandbox_text(path).stat().st_size == 0
    if view[2]:
        assert core._send_vk_chord([17, ord('S')], expected_hwnd=hwnd)
        until = time.monotonic() + 3
        while time.monotonic() < until and (not path.stat().st_size):
            time.sleep(0.05)
        assert path.read_text('utf-8-sig') == view[2]
        time.sleep(0.25)
    assert snapshot_note(hwnd, path) == view
    assert core._send_vk_chord([17, ord('W')], expected_hwnd=hwnd)
    time.sleep(0.65)
    assert snapshot_note(hwnd, path) is None
    if sandbox_text(path).read_text('utf-8-sig') == view[2]:
        path.unlink()
    return len(view[2])

def interrupt_test(verify, hotkey):
    path, hwnd, note = open_note()
    payload = '本地急停测试。' * 200
    orchestrator = SwiftDeskOrchestrator()
    try:
        assert orchestrator.guard_ready()
        with local_server('swiftdesk_core_mcp.py') as cli:
            verify()
            assert snapshot_note(hwnd, path) == note and (not get_stuck_modifiers())
            future = cli('tools/call', dict(name='input_chinese_text', arguments=dict(hwnd=hwnd, text=payload, strategy='unicode')), wait=False)
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline and get_signal_trace()['current_stage'] != 'unicode_send':
                time.sleep(0.003)
            if get_signal_trace()['current_stage'] != 'unicode_send':
                result = json.loads(future()['content'][0]['text'])
                raise RuntimeError('Inactive editor ' + str(result.get('code')))
            time.sleep(0.035)
            assert check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=True).allowed
            assert not get_stuck_modifiers()
            start = time.perf_counter_ns()
            if hotkey:
                g._send_os_chord([g.VK_LCONTROL, g.VK_LMENU, g.VK_ESCAPE], g.SWIFTDESK_KILL_INJECT_TAG)
            else:
                orchestrator.cancel_current()
            result = json.loads(future()['content'][0]['text'])
            orchestrator.kill_switch.wait_modifier_release_done(0.25)
            time.sleep(0.12)
            trace = get_signal_trace()
            stuck = get_stuck_modifiers()
            times = [trace[k] for k in ['signal_ns', 'core_ack_ns', 'release_done_ns']]
            ms = round((max(times) - start) / 1000000.0, 3) if all(times) else None
            assert orchestrator.reset_after_abort()
        count = close_note(hwnd, path, note, payload)
        # On the last check only, ask a session-restoring Notepad launched by this run to exit.
        # Never send a discard command or terminate an editor.
        if hotkey and ctypes.windll.user32.IsWindow(ctypes.c_void_p(hwnd)):
            verify()
            if (check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=True).allowed and
                    any(win['hwnd'] == hwnd and win['process_name'].lower() == 'notepad.exe'
                        for win in core.list_visible_windows())):
                close_target(hwnd)
        data = {'source': 'injected_ctrl_alt_esc' if hotkey else 'orchestrator_cancel', 'core_result': result.get('code'), 'characters': count, 'start_ns': start, 'to_core_and_release_ms': ms, 'trace': trace, 'stuck': stuck}
        ok = result.get('code') == 'ABORTED_BY_KILL_SWITCH' and 0 < count < len(payload) and (not stuck) and all(times) and (start <= times[0] <= min(times[1:])) and (max(times) - start <= 50000000) and (trace['active_stage_at_signal'] == 'unicode_send') and (trace['trigger_count'] == 1) and (trace['core_post_signal_events'] == trace['hook_observed_business_events_after_signal'] == 0)
        return (bool(ok), data)
    finally:
        orchestrator.close()

def calc_check(verify):
    app = core.tool_app_control('launch', target='计算器')
    assert app['ok'] and wait_result() == '0'
    hwnd = app['window']['hwnd']
    with local_server('hcu_guard.py') as cli:
        steps = []
        for names in (['清除'], ['四', '三', '乘以'], ['一', '七', '加'], ['六', '等于']):
            verify()
            assert available_mb() >= 500 and check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=True).allowed
            if not calc_parts(cli, names):
                return (False, dict(completed_batches=len(steps), last_display=g._read_gate_control()))
            steps.append(g._read_gate_control())
        verify()
        ok = steps[-1] == '737'
        if ok:
            close_target(hwnd)
        return (ok, dict(completed_batches=len(steps), displays=steps, expected='737'))

def close_target(hwnd):
    assert check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=True).allowed
    assert not get_stuck_modifiers()
    assert ctypes.windll.user32.PostMessageW(ctypes.c_void_p(hwnd), 16, 0, 0)
    end = time.monotonic() + 3
    while ctypes.windll.user32.IsWindow(ctypes.c_void_p(hwnd)):
        if time.monotonic() > end:
            raise RuntimeError('Test window is still open')
        time.sleep(0.075)

def settings_check(verify):
    app = core.tool_app_control('launch', target='ms-settings:easeofaccess-cursor')
    assert app['ok']
    hwnd = app['window']['hwnd']
    before = wait_result(True)
    with local_server('hcu_guard.py') as cli:
        verify()
        assert check_desktop_input_safe(expected_hwnd=hwnd, require_foreground=True).allowed
        tree = ax(cli, mode='observe', app='SystemSettings')
        matches = re.findall('button "文本光标指示器" \\[[^\\]]*?\\bchecked=(true|false)\\b', tree)
        after = g._read_gate_control(settings=True)
        verified = before == after and before in (0, 1) and (matches == ['true' if before else 'false'])
        verify()
        if verified:
            close_target(hwnd)
        return (verified, dict(read_only=True, hcu_matches_uia=verified, unchanged=before == after))

def main():
    if sys.argv[1:] != ['--live'] or not __debug__:
        raise SystemExit('Explicit --live and assertion checks required')
    import msvcrt
    folder = CACHE_DIR / 'validation'
    folder.mkdir(exist_ok=True, parents=True)
    with (folder / 'runner.lock').open('a+b') as owner:
        owner.seek(0)
        msvcrt.locking(owner.fileno(), msvcrt.LK_NBLCK, 1)
        safe_start()
        signature = g.hashes()
        run_id = time.strftime('components_%Y%m%d_%H%M%S_') + uuid.uuid4().hex[:8]
        print('Separate component evidence', run_id, signature['code_hash'], flush=True)
        with (LOGS_DIR / (run_id + '.jsonl')).open('x', encoding='utf-8') as log, monitor_test_desktop() as verify:
            for label, fn in (('hcu_calculator', calc_check), ('hcu_settings', settings_check), ('core_cancel', lambda v: interrupt_test(v, False)), ('core_tagged_hotkey', lambda v: interrupt_test(v, True))):
                verify()
                assert available_mb() >= 500 and (not get_stuck_modifiers())
                started = time.perf_counter()
                try:
                    ok, evidence = fn(verify)
                    verify()
                    if g.hashes() != signature:
                        raise RuntimeError('Signature changed')
                except Exception as exc:
                    import traceback
                    ok = False
                    evidence = dict(error=type(exc).__name__, line=traceback.extract_tb(exc.__traceback__)[-1].lineno)
                entry = dict(**signature, run_id=run_id, component=label, cloud=False, official_gate=False, success=ok, wall_ms=round((time.perf_counter() - started) * 1000, 2), evidence=evidence)
                log.write(json.dumps(entry, ensure_ascii=False) + '\n')
                log.flush()
                os.fsync(log.fileno())
                print(label, ok, evidence, flush=True)
                if not ok:
                    return 1
    return 0
if __name__ == '__main__':
    raise SystemExit(main())
