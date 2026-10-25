"""Add the encrypted connection settings table. Preview by default; exact DB required to apply."""
import argparse
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.orm import engine

parser = argparse.ArgumentParser()
parser.add_argument('--apply', action='store_true')
parser.add_argument('--database')
args = parser.parse_args()
sql = (Path(__file__).resolve().parents[1] / 'migrations/20261021_lead_connections.sql').read_text()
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
    print('Lead encrypted connection settings table ready.')
