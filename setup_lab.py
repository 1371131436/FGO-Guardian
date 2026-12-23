"""Create a fresh isolated BBC lab. Does not start BBC or change the original."""

from device import BBC, ROOT, R, json, hashlib, shutil, save

LAB = R / "bbc-lab"
EXE = "dist/BBchannel64/BBchannel.exe"
EXPECTED = "9ae07a667eb3705a5775bef56c50f9d476aeb5ea5d856022d787d5ff7b20f102"


def validate(root):
    if hashlib.sha256((root / EXE).read_bytes()).hexdigest() != EXPECTED:
        raise ValueError("Unsupported BBC build")
    if root == LAB:
        hook = (root / "dist/BBchannel64/tk/tk.tcl").read_bytes()
        if hook.count(source()) != 1:
            raise ValueError("Check Tk initialization")
        cfg = json.loads((root / "UIsettings.json").read_text(encoding="utf-8-sig"))
        if cfg["autoConnect"] != 1 or cfg["showAssistSettingBeforeStart"] != 1:
            raise ValueError("Check connection and confirmation")


def source():
    return (
        "source -encoding utf-8 {" + (ROOT / "guardian_tk.tcl").as_posix() + "}"
    ).encode()


def create():
    validate(BBC)
    if LAB.exists():
        validate(LAB)
        return
    shutil.copytree(
        BBC,
        LAB,
        ignore=lambda folder, names: (
            ["BBchannel"] if str(folder) == str(BBC / "dist") else []
        ),
    )
    init = LAB / "dist/BBchannel64/tk/tk.tcl"
    with init.open("ab") as stream:
        stream.write(b"\n" + source() + b"\n")
    path = LAB / "UIsettings.json"
    cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    cfg.update(autoConnect=1, showAssistSettingBeforeStart=1)
    save(path, cfg)
    validate(LAB)


if __name__ == "__main__":
    create()
    print("Verified", LAB)
