#!/usr/bin/env python3
"""Fix onclick handlers in web.py: replace with data-action attributes + event delegation."""
import re

with open("src/anti_conver/web.py", encoding="utf-8") as f:
    src = f.read()

# Find script block
s = src.find("<script>")
e = src.find("</script>")
if s == -1:
    print("NO SCRIPT BLOCK"); exit(1)
before = src[:s]
js_block = src[s+8:e]
after = src[e+9:]

print(f"JS block: {len(js_block)} chars")
print(f"Before: {len(before)}, After: {len(after)}")

# All onclick patterns in JS that need fixing
fixes = [
    # Streaming criticism status buttons (item)
    ('onclick="setCritStatus(\'+item.id+\',\\'resolved\\')"', 'data-action="crit-resolve" data-id="+item.id+"'),
    ('onclick="setCritStatus(\'+item.id+\',\\'disputed\\')"', 'data-action="crit-dispute" data-id="+item.id+"'),
    ('onclick="setCritStatus(\'+item.id+\',\\'ignored\\')"', 'data-action="crit-ignore" data-id="+item.id+"'),
    # toggleDim streaming
    ('onclick="toggleDim(\'+item.dimension+\')"', 'data-action="toggle-dim" data-dim="+item.dimension+"'),
    ('onclick="toggleDim(\'+d+\')"', 'data-action="toggle-dim" data-dim="+d+'),
    # Per-crit list (c object)
    ("onclick=\"setCritStatus('+c.id+',\\'resolved\\');renderRevModeContent()",
     'data-action="crit-resolve-render" data-id="+c.id+"'),
    ("onclick=\"setCritStatus('+c.id+',\\'disputed\\');renderRevModeContent()",
     'data-action="crit-dispute-render" data-id="+c.id+"'),
    ("onclick=\"setCritStatus('+c.id+',\\'ignored\\');renderRevModeContent()",
     'data-action="crit-ignore-render" data-id="+c.id+"'),
    # showRound
    ('onclick="showRound(+r.round_number+)"', 'data-action="show-round" data-round="+r.round_number+"'),
    # switchRevMode tabs
    ("onclick=\"switchRevMode('free')\"", 'data-action="rev-mode" data-mode="free"'),
    ("onclick=\"switchRevMode('per-crit')\"", 'data-action="rev-mode" data-mode="per-crit"'),
    ("onclick=\"switchRevMode('conversational')\"", 'data-action="rev-mode" data-mode="conversational"'),
    # Revision panel buttons
    ('onclick="hideRevision()"', 'data-action="hide-revision"'),
    ('onclick="submitRevision()"', 'data-action="submit-revision"'),
    ('onclick="hideRevision()"', 'data-action="hide-revision"'),
    ('onclick="submitRevision()"', 'data-action="submit-revision"'),
]

fixed = 0
for old, new in fixes:
    if old in js_block:
        js_block = js_block.replace(old, new)
        print(f"FIXED: {old[:60]}")
        fixed += 1

print(f"\nTotal fixes: {fixed}")

# Now add event delegation function at end of JS (before DOMContentLoaded)
delegation_fn = '''
// Event delegation — handles all data-action attributes
document.addEventListener("click", function(e) {
  var el = e.target.closest("[data-action]");
  if (!el) return;
  var action = el.dataset.action;
  var id = el.dataset.id || "";
  var mode = el.dataset.mode || "";
  var dim = el.dataset.dim || "";
  var round = el.dataset.round || "";
  if (action === "start-analysis") { startAnalysis(); return; }
  if (action === "reset-all") { resetAll(); return; }
  if (action === "hide-revision") { hideRevision(); return; }
  if (action === "submit-revision") { submitRevision(); return; }
  if (action === "toggle-dim") { toggleDim(dim); return; }
  if (action === "show-round") { showRound(round ? parseInt(round) : 0); return; }
  if (action === "rev-mode") { switchRevMode(mode); return; }
  if (action === "crit-resolve" || action === "crit-resolve-render") {
    setCritStatus(id, "resolved");
    if (action === "crit-resolve-render") renderRevModeContent();
    return;
  }
  if (action === "crit-dispute" || action === "crit-dispute-render") {
    setCritStatus(id, "disputed");
    if (action === "crit-dispute-render") renderRevModeContent();
    return;
  }
  if (action === "crit-ignore" || action === "crit-ignore-render") {
    setCritStatus(id, "ignored");
    if (action === "crit-ignore-render") renderRevModeContent();
    return;
  }
});

'''

# Insert delegation before DOMContentLoaded
dom_ready = "document.addEventListener(\"DOMContentLoaded\", init);"
if dom_ready in js_block:
    js_block = js_block.replace(dom_ready, delegation_fn + "\n" + dom_ready)
    print("Delegation handler added")
else:
    js_block += delegation_fn
    print("Delegation handler appended")

# Write back
new_src = before + "<script>" + js_block + "</script>" + after
with open("src/anti_conver/web.py", "w", encoding="utf-8") as f:
    f.write(new_src)
print(f"Written: {len(new_src)} chars")
