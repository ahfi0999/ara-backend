"""Explicit, additive dev migration. Default is preview, never startup DDL."""
import argparse
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.orm import engine

parser = argparse.ArgumentParser()
parser.add_argument('--apply', action='store_true')
parser.add_argument('--database', help='Exact approved development database name')
args = parser.parse_args()
sql = (Path(__file__).resolve().parents[1] / 'migrations/20261011_trainee_access.sql').read_text(encoding='utf-8')
if not args.apply:
    print(sql)
else:
    if not args.database or 'dev' not in args.database.lower():
        parser.error('An explicit development database name is required')
    with engine().begin() as connection:
        if connection.exec_driver_sql('SELECT current_database()').scalar() != args.database:
            raise SystemExit('Configured database does not match the approved target')
        connection.exec_driver_sql("SET LOCAL lock_timeout='5s'")
        connection.exec_driver_sql("SET LOCAL statement_timeout='30s'")
        connection.exec_driver_sql(sql)
    print('Trainee access tables ready; existing enrollments and IDs unchanged.')
