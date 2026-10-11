"""Build a Linux x86_64 Python 3.12 Lambda ZIP, including native wheels.

Run from the repository root. Output is under ignored .runtime, never includes
local environment files or credentials, and can be built on Windows or Linux.
"""
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]


def main():
    output = ROOT / '.runtime' / 'lambda-backend.zip'
    output.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='fiona-lambda-') as folder:
        subprocess.run([
            sys.executable, '-m', 'pip', 'install', '--target', folder,
            '--platform', 'manylinux2014_x86_64', '--implementation', 'cp',
            '--python-version', '3.12', '--only-binary=:all:', '--no-compile',
            '-r', str(ROOT / 'requirements-lambda.txt'),
        ], check=True, cwd=ROOT)
        total = 0
        with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
            for base, prefix in [(Path(folder), ''), (ROOT / 'app', 'app'),
                                 (ROOT / 'certificates', 'certificates')]:
                for path in sorted(base.rglob('*')):
                    if not path.is_file() or '__pycache__' in path.parts or path.suffix == '.pyc':
                        continue
                    relative = Path(prefix) / path.relative_to(base)
                    if path.name.startswith('.env'):
                        raise RuntimeError('Environment file must never be packaged')
                    data = path.read_bytes()
                    info = zipfile.ZipInfo(relative.as_posix())
                    info.create_system = 3
                    info.external_attr = 0o100644 << 16
                    info.compress_type = zipfile.ZIP_DEFLATED
                    archive.writestr(info, data)
                    total += len(data)
        if total > 250 * 1024 * 1024:
            raise RuntimeError('Lambda uncompressed package exceeds 250 MiB')
        print(f'Package: {output.name}; compressed={output.stat().st_size}; uncompressed={total}')


if __name__ == '__main__':
    main()
