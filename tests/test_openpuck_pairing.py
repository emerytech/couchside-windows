"""Exercise the Windows agent with synthetic pairing records and no USB hardware."""
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location('op_win', Path(__file__).resolve().parents[1] / 'couchsided-win.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def test_pair_plan():
    def empty(n):
        return [dict(slot=i, used=False, record=bytes(24)) for i in range(n)]

    fresh = m._op_pair_plan('PUCK', 'CONTROLLER', empty(4), empty(2))
    assert fresh['puck_record'][:8] == fresh['controller_record'][:8] != bytes(8)
    # A user-editable label on either side can look exactly like a serial.
    for receiver, pad in ((True, False), (False, True), (True, True)):
        pb, cb = empty(4), empty(2)
        if receiver: pb[0] = dict(slot=0, used=True, record=b'12345678CONTROLLER'.ljust(24, b'\0'))
        if pad: cb[0] = dict(slot=0, used=True, record=b'ABCDEFGHPUCK'.ljust(24, b'\0'))
        try: m._op_pair_plan('PUCK', 'CONTROLLER', pb, cb)
        except ValueError as exc: assert 'Advanced pairing' in str(exc)
        else: raise AssertionError('editable name was trusted as a pairing')
    # Reuse the matching record even if a different row has a misleading name.
    pb[2] = dict(slot=2, used=True, record=b'ABCDEFGHCustom'.ljust(24, b'\0'))
    plan = m._op_pair_plan('PUCK', 'CONTROLLER', pb, cb)
    assert plan['puck_slot'] == 2 and plan['controller_slot'] == 0
    assert plan['puck_record'] == pb[2]['record'] and plan['controller_record'] == cb[0]['record']


if __name__ == '__main__':
    test_pair_plan()
    print('PASS Windows pairing identity')
