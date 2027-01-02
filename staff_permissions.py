"""Server-owned permission ceilings. An individual override can only remove role rights."""
COMMON = frozenset(('players','fairplay','intelligence','appeals','warning','mute','restrict','logs','tournaments'))
SENIOR = frozenset(('resolve_appeals','reverse','manage_tournaments','announce'))
SENSITIVE = frozenset(('permanent_ban','staff_appointments','system_dashboard','edit_elo','raw_ip','account_deletion'))
KEYS = tuple(sorted(COMMON | SENIOR | SENSITIVE))

def ceiling(role):
    return COMMON | SENIOR if role in ('admin','founder') else COMMON if role=='moderator' else frozenset()

def effective(conn, token, role):
    allowed=ceiling(role)
    if role=='founder':return allowed | SENSITIVE
    if not allowed:return allowed
    rows=conn.execute('SELECT permission FROM arena_staff_denials WHERE player_token=?',(token,)).fetchall()
    grants=conn.execute('SELECT permission FROM arena_staff_grants WHERE player_token=?',(token,)).fetchall()
    return (allowed - {r['permission'] for r in rows}) | ({r['permission'] for r in grants} & SENSITIVE)

def schema(conn):
    conn.execute('CREATE TABLE IF NOT EXISTS arena_staff_grants (player_token TEXT NOT NULL, permission TEXT NOT NULL, PRIMARY KEY(player_token,permission))')
    conn.execute('CREATE TABLE IF NOT EXISTS arena_staff_denials (player_token TEXT NOT NULL, permission TEXT NOT NULL, PRIMARY KEY(player_token,permission))')

def replace(conn, token, role, permissions):
    if not isinstance(permissions,list) or any(not isinstance(p,str) or p not in (ceiling(role) | SENSITIVE) for p in permissions):
        return False
    conn.execute('DELETE FROM arena_staff_denials WHERE player_token=?',(token,))
    conn.execute('DELETE FROM arena_staff_grants WHERE player_token=?',(token,))
    for p in SENSITIVE & set(permissions):
        conn.execute('INSERT INTO arena_staff_grants(player_token,permission) VALUES(?,?)',(token,p))
    for p in ceiling(role)-set(permissions):
        conn.execute('INSERT INTO arena_staff_denials(player_token,permission) VALUES(?,?)',(token,p))
    return True
