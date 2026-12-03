"""The runner's writes to its four shared kv keys, as the runner makes them (the same helper and the same
function each call site passes), and the old pattern they replaced."""
import time

KEYS = ("flagged", "l_gone_since", "nzb_miss", "local_damaged")


def write_one(rn, db, key, name):
    if key == "flagged":
        rn._flag_add(db, {name})
    elif key == "l_gone_since":  # _l_gone stores the first missing time of a row
        rn._kv_update(db, "l_gone_since", lambda cur: {**(cur or {}), name: 1.0}, {})
    elif key == "nzb_miss":  # _demote_inner, qualify found no exact NZB
        rn._kv_update(db, "nzb_miss", lambda cur: {**(cur or {}), name: 2.0}, {})
    elif key == "local_damaged":
        rn._kv_update(db, "local_damaged", lambda cur: {**(cur or {}), name: [1, 2]}, {})


def clear_one(rn, db, key, name):
    if key == "flagged":
        rn._flag_discard(db, {name})
    elif key == "l_gone_since":
        rn._gone_cache = {name: 1.0}
        rn._gone_clear(db, name)
    else:
        rn._kv_update(db, key, lambda cur: {k: v for k, v in (cur or {}).items() if k != name}, {})


def old_write_one(st, db, key, name, pause=0.0):
    """The code before: read the value, change it, write it all back, with no lock around the three."""
    cur = st.kv_get(db, key, [] if key == "flagged" else {})
    time.sleep(pause)
    if key == "flagged":
        cur = sorted(set(cur) | {name})
    else:
        cur = {**cur, name: 1.0}
    st.kv_set(db, key, cur)


def names(value):
    return set(value) if isinstance(value, (list, dict)) else set()
