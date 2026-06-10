"""
WSGI entry point for Apache mod_wsgi.

Apache VirtualHost example: see apache.conf in this directory.

Activation (Linux):
    sudo ln -s /path/to/XnTrader/dashboard/web/apache.conf /etc/apache2/sites-available/xntrader.conf
    sudo a2ensite xntrader
    sudo systemctl reload apache2

Windows (XAMPP / mod_wsgi):
    Copy apache.conf content to httpd-vhosts.conf or Include it.
"""
import sys
import os

# ── Adjust this path to the actual root of the XnTrader project ───────────
XNTRADER_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))

if XNTRADER_ROOT not in sys.path:
    sys.path.insert(0, XNTRADER_ROOT)

# mod_wsgi expects the callable to be named 'application'
from dashboard.web.app import app as application  # noqa: E402
