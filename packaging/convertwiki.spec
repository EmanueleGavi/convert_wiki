# PyInstaller spec – builds a single-file ``convertwiki`` executable for the current OS
# (Windows .exe, macOS binary + .app bundle, Linux binary).
#
#   pyinstaller packaging/convertwiki.spec --noconfirm
#
# PyInstaller cannot cross-compile: run it on each target OS (see .github/workflows/build.yml).
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve().parent
sys.path.insert(0, str(ROOT))
from convertwiki import __version__  # noqa: E402

hidden = []
for pkg in ("convertwiki", "uvicorn", "pdfminer", "pdfplumber", "docx", "pptx", "openpyxl", "bs4", "striprtf",
            "multipart", "python_multipart"):
    try:
        hidden += collect_submodules(pkg)
    except Exception:
        pass
hidden += ["lxml.etree", "lxml._elementpath", "yaml", "tomllib", "mailbox", "email.policy", "pypdfium2", "pypdf"]

datas = [(str(ROOT / "convertwiki" / "web"), "convertwiki/web")]
for pkg in ("pdfminer", "docx", "pptx", "pypdfium2", "pypdfium2_raw"):
    try:
        datas += collect_data_files(pkg)
    except Exception:
        pass

optional_binaries = []
try:  # pypdfium2 ships a native library used for PDF OCR rendering
    from PyInstaller.utils.hooks import collect_dynamic_libs

    optional_binaries += collect_dynamic_libs("pypdfium2_raw")
except Exception:
    pass

a = Analysis(
    [str(ROOT / "packaging" / "entry.py")],
    pathex=[str(ROOT)],
    binaries=optional_binaries,
    datas=datas,
    hiddenimports=hidden,
    excludes=["tkinter", "matplotlib", "numpy.tests", "IPython", "pytest"],
    noarchive=False,
)
pyz = PYZ(a.pure)

icon = None
for candidate in ("convertwiki.ico", "convertwiki.icns"):
    p = ROOT / "packaging" / candidate
    if p.exists() and ((sys.platform == "win32") == candidate.endswith(".ico")):
        icon = str(p)

version_file = None
if sys.platform == "win32":
    nums = tuple(int(x) for x in (__version__.split(".") + ["0", "0", "0"])[:4])
    version_file = Path(workpath) / "version_info.txt"
    version_file.parent.mkdir(parents=True, exist_ok=True)
    version_file.write_text(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={nums}, prodvers={nums}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1,
                    subtype=0x0, date=(0, 0)),
  kids=[StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'ConvertWiki'),
      StringStruct('FileDescription', 'ConvertWiki - markdown wiki, converter, MCP and RAG toolkit'),
      StringStruct('FileVersion', '{__version__}'), StringStruct('InternalName', 'convertwiki'),
      StringStruct('OriginalFilename', 'convertwiki.exe'), StringStruct('ProductName', 'ConvertWiki'),
      StringStruct('ProductVersion', '{__version__}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])])
""", encoding="utf-8")

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="convertwiki",
    console=True,          # keeps logs visible and allows `convertwiki mcp` over stdio
    upx=False,
    strip=False,
    icon=icon,
    version=str(version_file) if version_file else None,
)

if sys.platform == "darwin":
    app = BUNDLE(
        exe,
        name="ConvertWiki.app",
        icon=icon,
        bundle_identifier="com.convertwiki.app",
        version=__version__,
        info_plist={"CFBundleShortVersionString": __version__, "NSHighResolutionCapable": True,
                    "LSBackgroundOnly": False},
    )
