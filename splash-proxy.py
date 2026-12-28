#!/usr/bin/env python3
"""Thin executable entry point for splash-proxy."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from splash_proxy.cli import main

if __name__ == "__main__":
    sys.exit(main())
