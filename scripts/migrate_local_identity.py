"""Add the tables and columns for our own sign-in (accounts, sessions, 2-step login).

Preview by default; --apply needs --database naming the approved target. Every file is safe to run
again (IF NOT EXISTS / ON CONFLICT), so this always applies the full list in order.
"""
import argparse
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.orm import engine

FILES = ('20261130_local_identity.sql', '20261209_two_step_login.sql')

parser = argparse.ArgumentParser()
parser.add_argument('--apply', action='store_true')
parser.add_argument('--database')
args = parser.parse_args()
folder = Path(__file__).resolve().parents[1] / 'migrations'
sql = '\n'.join((folder / name).read_text(encoding='utf-8') for name in FILES)
if not args.apply:
    print(sql)
else:
    if not args.database:
        parser.error('--database must name the approved target')
    with engine().begin() as connection:
        if connection.exec_driver_sql('SELECT current_database()').scalar() != args.database:
            raise SystemExit('Configured database does not match target')
        connection.exec_driver_sql("SET LOCAL lock_timeout='5s'")
        connection.exec_driver_sql("SET LOCAL statement_timeout='30s'")
        connection.exec_driver_sql(sql)
    print('Local identity schema ready.')
