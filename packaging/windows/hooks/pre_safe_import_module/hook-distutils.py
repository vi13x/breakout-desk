# The application does not execute Python package builds at runtime. PyInstaller's
# default Python 3.12 hook aliases the installed build toolchain before exclusions
# are applied; disable that aliasing when distutils/setuptools are excluded.
def pre_safe_import_module(api):
    pass
