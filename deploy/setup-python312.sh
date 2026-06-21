#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# One-time server setup: install Python 3.12 on Ubuntu 22.04 ARM64.
#
# Why 3.12 instead of the system 3.10:
#   scikit-learn 1.9.0 and xgboost 2.0.3 have pre-built ARM64 manylinux wheels
#   for Python 3.12.  On 3.10 you may be forced to compile from source
#   (slow, requires extra build deps).  3.12 is the safe choice for ARM64.
#
# Run once as mabo (or any sudo-capable user):
#   bash deploy/setup-python312.sh
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

echo "==> Adding deadsnakes PPA for Python 3.12"
sudo add-apt-repository -y ppa:deadsnakes/ppa
sudo apt update -q

echo "==> Installing Python 3.12 and build tools"
# python3.12-distutils does NOT exist: distutils was removed from the Python
# 3.12 stdlib and is no longer packaged separately.  pip 21.3+ does not need
# it (uses importlib.metadata instead).
sudo apt install -y \
  python3.12 \
  python3.12-venv \
  python3.12-dev \
  gcc g++ make \
  libffi-dev libssl-dev \
  libblas-dev liblapack-dev \
  gfortran

echo "==> Verifying"
python3.12 --version
python3.12 -c "import ssl; print('ssl ok')"

echo ""
echo "✓ Python 3.12 ready.  The deploy script will use /usr/bin/python3.12 for the venv."
