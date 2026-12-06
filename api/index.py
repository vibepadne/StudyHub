"""Vercel Python entrypoint.

Vercel's Python runtime needs a WSGI callable named ``app`` in an
``index.py``; the Django project itself keeps its application in
``studyhub.wsgi``. ``vercel.json`` rewrites every non-static route here so
all page, API and /media/ requests reach Django (whose protected_media
view enforces upload/share permissions for DB-stored files).
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "studyhub.settings")

from studyhub.wsgi import application  # noqa: E402

app = application
