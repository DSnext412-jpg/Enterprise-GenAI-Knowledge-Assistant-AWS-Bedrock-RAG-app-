"""Lambda entry points.

Each module exposes ``handler(event, context)``. The deployment package root is
``lambda/src`` so handlers are addressed as ``handlers.<name>.handler`` and can
import ``assistant_core`` directly - no bundling step required.
"""
