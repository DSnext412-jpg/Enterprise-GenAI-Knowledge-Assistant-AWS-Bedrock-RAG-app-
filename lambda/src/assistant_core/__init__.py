"""Shared runtime library for the Enterprise GenAI Knowledge Assistant.

The package is intentionally dependency-free beyond ``boto3`` (provided by the
Lambda runtime). That keeps the deployment package small, removes the need for
a bundling step or a Docker build during ``cdk deploy``, and makes every module
unit-testable on a laptop.
"""

__all__ = ["__version__"]

__version__ = "1.0.0"
