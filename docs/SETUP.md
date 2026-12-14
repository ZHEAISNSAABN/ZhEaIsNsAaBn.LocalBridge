# LocalBridge v0.4 — one-paste setup (home PC, PowerShell)

Your manual step shrinks to this. Paste in PowerShell on the home PC:

```powershell
# 1. Get the bridge (clone once; on later runs this pulls instead)
if (Test-Path ZhEaIsNsAaBn.LocalBridge) { git -C ZhEaIsNsAaBn.LocalBridge pull } else { git clone https://github.com/ZHEAISNSAABN/ZhEaIsNsAaBn.LocalBridge.git }
cd ZhEaIsNsAaBn.LocalBridge

# 2. Generate bridge.json from your parent folder (finds every project with .git)
python tools/make_bridge_config.py D:\Workspaces\ACIGNewWorld\GeneralClaimsProjs

# 3. Start the bridge
python localbridge_git_lite.py --config bridge.json --bind 100.99.1.105 --port 8765 --allow 100.83.113.99
```

Notes:
- `tools/make_bridge_config.py` is in the repo to the chat message (and a push to the
  repo is one tap away). If it is not in the clone yet, save the attached
  file into the `ZhEaIsNsAaBn.LocalBridge` folder before step 2.
- The generator backs up any existing `bridge.json` to `bridge.json.bak`,
  prints every project it found, and never descends into a repo. Add
  `--depth 2` if some projects sit one folder deeper, `--dry-run` to preview.
- If your projects live under a different parent, swap the path in step 2
  (multiple parents are fine: list them all).
- Once step 3 is running you do nothing else: a watch on my side probes
  `/health` + `/repos` every ~15 minutes, and the moment v0.4 answers it
  runs the gitignore + hygiene check across every project and reports
  here in the SlopThreshold chat. Findings only (paths/sizes/modes),
  never file contents.
