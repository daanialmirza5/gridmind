#!/bin/sh
# Vercel build step for the API (see vercel.json). Seeds the synthetic database once at build
# time, so a cold start only unpacks it (api/index.py) instead of running the 30 s seed.
# The seed runs in a throwaway virtualenv so its packages stay out of the function bundle.
set -eu
mkdir -p data public
printf 'User-agent: *\nDisallow: /\n' > public/robots.txt
python3 -m venv /tmp/gridmind-seed-env
/tmp/gridmind-seed-env/bin/pip install --quiet --disable-pip-version-check -r requirements.txt
rm -f data/gridmind-seed.db data/gridmind-seed.db.gz
DATABASE_URL=sqlite:///data/gridmind-seed.db /tmp/gridmind-seed-env/bin/python -m seed.run_seed
gzip -9 data/gridmind-seed.db
ls -l data