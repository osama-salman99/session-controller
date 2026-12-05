"""Plan usage shows Health's limit rings, open, and folds to one line on a tap.

The rings stand in place of the two bars, with nothing else from Health's
page, then open by default with the space used better.
Checks the page draws Health's shared row <usage-rings fit> (which limits, their
rings, side by side when wide) and keeps no list of limits of its own, that the
section starts open with no empty heading line above the rings, that a tap on the
rings folds it, and that it waits for the row with a way out when the phone still
runs the old usage.js.
Run: python3 tests/test_usage_rings.py
"""
import ast
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, '..', 'server.py')).read()
page = ast.literal_eval(re.search(r'^PAGE = (r""".*?""")', src, re.S | re.M).group(1))

bad = []
sec = re.search(r'<section class="quota open" id="quota" hidden>(.*?)</section>', page, re.S)
if not sec:
    bad.append('the usage section does not start open')
else:
    head = re.search(r'<button[^>]*id="quota-head"[^>]*>', sec.group(1))
    if not head or 'aria-expanded="true"' not in head.group(0):
        bad.append('the heading does not say it starts open')
    # Open, the folded line's room goes too: it left an empty 44pt band above the rings.
    if '.quota.open .qhw{grid-template-rows:0fr}' not in page:
        bad.append('open, an empty heading line still sits above the rings')
    if "box.querySelector('.qi').onclick = () => { if (open) toggle(); };" not in page:
        bad.append('a tap on the open rings does not fold them')
    # No arrow on the card: the card itself still opens and folds.
    if '<svg' in sec.group(1).split('id="quota-body"')[0]:
        bad.append('the heading still has an arrow')
    if 'qh>svg' in page:
        bad.append('arrow styles are left behind')
    if "head.onclick = toggle;" not in page or "box.classList.toggle('open', open)" not in page:
        bad.append('the card no longer opens on a tap')
    if 'id="rings"' not in sec.group(1):
        bad.append('no place for the rings')
if '<usage-bar' in page or "'usage-bar'" in page:
    bad.append('the old bars are still on the page')
# The whole row is Health's: Health's Claude tab and
# this page had each their own list of limits and their own ring-placing code.
if '<usage-rings class="rings" id="rings" fit>' not in page or 'rings.update(L)' not in page:
    bad.append('the page does not draw the shared row of rings, side by side when wide')
if "createElement('usage-ring')" in page or "'5-hour'" in page or 'L.five_h' in page or 'L.seven_d' in page:
    bad.append('the page still lists the limits or places the rings itself')
if "localStorage" in page.split('// Plan usage:', 1)[-1].split('})();', 1)[0]:
    bad.append('the fold is remembered, so it would not start open')
if 'let qtimer, open = true;' not in page:
    bad.append('the script does not start open')
if "customElements.whenDefined('usage-rings')" not in page or 'setTimeout(() => ok(false)' not in page:
    bad.append('no way out while the phone runs the old usage.js')
# Folded, the heading shows each limit as a small ring with what is left, not pills only for the windows in trouble.
js = page.split('// Plan usage:', 1)[-1]
if "chips.innerHTML = wins.map(" not in js or 'R.mini(w.left)' not in js:
    bad.append('the folded heading does not show a small ring per limit')
# The small rings are the shared file's: Sessions' own copy kept the old arc direction
# when the big ring changed.
if "R = customElements.get('usage-ring')" not in js or '<circle class="f"' in js:
    bad.append('the folded heading draws its own small rings, not the shared ones')
print('FAIL: ' + '; '.join(bad) if bad else 'PASS')
sys.exit(1 if bad else 0)
