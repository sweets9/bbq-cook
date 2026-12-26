/* In-app help: "How to use your Komodo" and how the app thinks. Plain HTML string. */
window.HELP_HTML = `
<h1>How to use your Komodo</h1>
<div class="card">
<h2>The two vents</h2>
<p><b>Bottom vent (the slider under the firebox)</b> lets air in. It sets the <b>baseline</b>: how big the fire can get.
<b>Top vent (cap / daisy wheel)</b> lets smoke out. Once it is the tighter of the two it <b>fine-tunes</b> the temperature.</p>
<p>Starting points for 120-130 °C: bottom about 1-2 cm open, top about 25-33%. Every kamado is different; the app records what
actually held steady on <i>your</i> egg and suggests that next time (“last time 18 mm and 25% held 125 °C”).</p>
<ul>
<li><b>Small moves.</b> A couple of millimetres at the bottom or one notch (5%) at the top.</li>
<li><b>Wait 10-15 minutes</b> after any move before deciding on the next one. Ceramic responds slowly.</li>
<li><b>One change at a time,</b> or you can't tell which one worked.</li>
<li><b>Leave it alone</b> is usually the right answer.</li>
</ul>
</div>
<div class="card">
<h2>Lighting for low and slow</h2>
<ol>
<li>Stir the old ash through the grate and empty the ash pit. Ash blocks air and makes the vents unpredictable.</li>
<li>Fill with lump: big pieces at the bottom, smaller on top. For a 12 h cook, fill to the top of the fire ring.</li>
<li>Light <b>one spot</b> in the middle-top with a natural fire starter. Lid open about 10 minutes.</li>
<li>Close the lid with both vents fully open. Start closing <b>early</b>: the top when the pit is ~40 °C below target, the bottom
about 20 °C below. The app tells you when.</li>
<li>Hold it steady for 30-45 minutes before the meat goes on, until the thick white smoke turns thin and blue.</li>
</ol>
<p><b>Why so careful?</b> A kamado is a ceramic oven. Overshoot by 30 °C and it can take an hour or more to come back down,
because the walls are full of heat. Creeping up is easy; coming down isn't.</p>
</div>
<div class="card">
<h2>Lid, meat on, wrapping</h2>
<p>Opening the lid dumps the hot air; the pit probe can drop 30-60 °C in a minute and bounce back once you close it, often a little
higher as the fire gulps air. <b>Don't touch the vents for that.</b> The app recognises the signature (fast drop, recovery) and stays quiet.</p>
<p>Cold meat going on pulls the pit down for 30-60 minutes. The coach makes one small correction if it stays low.</p>
</div>
<div class="card" id="help-graph">
<h2>Reading the graph</h2>
<p>Every connected probe, exactly as it reads: nothing is smoothed. The shaded band is the pit target. Dotted line: your meat target.
The short dashes at the end show where each line is heading if nothing changes.</p>
<ul>
<li><b>Slope matters more than the number.</b> A pit 10 °C low but climbing 5 °C every 5 minutes needs nothing. A pit on target and climbing that fast needs less air now.</li>
<li><b>A cliff, then a bounce</b> is the lid. Ignore it.</li>
<li><b>A slow sag with the vents unchanged</b> is ash or charcoal running out.</li>
<li><b>Meat flat at 65-75 °C for hours</b> is the stall. Normal for brisket and shoulder.</li>
</ul>
<p>Marks along the top: V vents, L lid, C charcoal, M meat on, W wrapped, S step, ! alarm. Slide a finger along to read values. Pinch to zoom.
Tap a probe to hide or show it.</p>
</div>
<div class="card">
<h2>You're the cook</h2>
<p>Advice is advice. Tap a vent on the advice card and pick what you actually did: two taps, by eye is fine. I work from that, not from what I suggested.
<b>No thanks, I'll do it my way</b> drops the advice for an hour unless things get clearly worse. Under <b>Change anything</b> you can set the pit and meat targets, move to any
step, edit the stages, fix times, swap probes, set your own alerts, or switch vent advice off. <b>Just monitor probes</b> is a cook with no steps or advice at all.</p>
</div>
<div class="card">
<h2>Relighting hot coals</h2>
<p>Coals still over about 100 °C with both vents wide open can climb 50 °C in five minutes. Start with the vents near their normal setting, not wide open,
and choose <b>Fire is lit</b> when you start the cook. If it does take off, close <b>both</b> vents: bottom first. With either one shut there is no airflow at all, so never leave
it like that for long unless you want the fire out.</p>
</div>
<div class="card" id="help-crackling">
<h2>Pork crackling on a kamado</h2>
<ol>
<li>Dry the rind: uncovered in the fridge overnight, then paper towel. This matters most.</li>
<li>Oil and plenty of fine salt just before it goes on.</li>
<li>Roast gently until the meat is nearly there. No water in the drip tray after that: steam softens rind.</li>
<li>Take the meat off and tent it while the pit climbs to about 240 °C. Leaving it on overcooks it.</li>
<li>Back on, rind up and high in the dome, for 15-20 minutes at that heat. Turn it if one side is ahead.</li>
<li>Rest it uncovered.</li>
</ol>
<p>You can do the hot part first, but a kamado takes 30 minutes or more to cool down, so finishing hot is easier to control.</p>
</div>
<div class="card" id="help-safety">
<h2>Food safety temperatures</h2>
<p>Centre of the thickest part, not touching bone.</p>
<table><tbody>
<tr><td>Whole cuts of pork, beef, lamb</td><td><b>63 °C + 3 min rest</b></td></tr>
<tr><td>Rolled, stuffed, minced, tenderised, moisture-infused, sausages</td><td><b>75 °C</b></td></tr>
<tr><td>Chicken, turkey, duck</td><td><b>75 °C</b></td></tr>
<tr><td>Fish</td><td><b>63 °C</b></td></tr>
<tr><td>Raw ham</td><td><b>71 °C</b></td></tr>
<tr><td>Cooked ham, reheated</td><td><b>60 °C</b></td></tr>
<tr><td>Keeping food hot</td><td><b>60 °C or more</b></td></tr>
</tbody></table>
<p class="small">Sources: <a href="https://www.foodauthority.nsw.gov.au/consumer/food-safety-home/cooking-temperatures" target="_blank" rel="noopener">NSW Food Authority</a>;
<a href="https://www.foodsafety.asn.au/topic/meat-thermometers/" target="_blank" rel="noopener">Food Safety Information Council, meat thermometers</a>;
<a href="https://www.foodsafety.asn.au/topic/temperature-danger-zone/" target="_blank" rel="noopener">danger zone</a>. Read 25 Dec 2026. Where they differ I use the higher number.</p>
</div>
<div class="card" id="help-fuel">
<h2>Fresh charcoal, leftovers and relighting</h2>
<p>The same vent opening does different things as the load burns down. <b>Fresh lump, above all small bits, flares</b>: I close down earlier and warn sooner.
<b>Heat beads</b> are steadier. <b>Big leftover chunks fade</b>: I ask for charcoal instead of opening the vents ever wider.</p>
<p>The amount left is only an estimate, so I trust the pit more. If it keeps dropping for half an hour at a setting that should hold, the fire is running out, whatever I
thought was in there. If it looks different to you, tap <b>¼, ½, ¾</b> or <b>Almost out</b> on the Charcoal card.</p>
<p>After relighting, tap <b>I relit it</b>. Firelighter flame can push the pit probe up 80 °C in minutes, so I ignore it for about 8 minutes.</p>
<h2>Measuring charcoal</h2>
<ul>
<li><b>Heat beads:</b> count them in. Weigh 10 on kitchen scales once (Settings, Charcoal) and I turn counts into kilos.</li>
<li><b>Lump:</b> every piece is different, so weigh it: stand the bag on bathroom or luggage scales before and after filling.</li>
<li><b>After the cook:</b> when it's cold, shake off the ash and count or weigh what's left, or just tap ¼, ½ or ¾. That goes on the cook's review page.</li>
</ul>
<p>Each time you record leftovers I compare what you really burned with what I expected, and adjust the next suggestion. I also take the leftovers off what you need to add.
Beads give roughly three quarters of the heat of the same weight of lump and leave more ash, so clear the ash more often on long cooks. All of these are estimates.</p>
</div>
<div class="card">
<h2>Fuel and ash</h2>
<p>Low and slow at 125 °C burns roughly 0.2-0.3 kg of lump an hour (estimate). Signs you're running out: the pit sags even though you
keep opening up. First try poking the ash through the grate with a rod through the bottom vent (ash smothers the fire);
if that doesn't help in 15 minutes, add 1-2 kg of lump. After adding lump, set the bottom vent back to its normal position:
fresh lump on hot coals catches fast.</p>
<p>To finish, close both vents fully. The fire goes out and the leftover lump is good for next time.</p>
</div>
<div class="card">
<h2>Probes: where they go and what they're for</h2>
<p><b>Grate (pit) probe:</b> clipped to the grate at meat level, a few cm from the meat, not touching metal. <b>All vent advice comes from this probe.</b>
If you only have one pit probe, it goes here.</p>
<p><b>Meat probe(s):</b> into the thickest part, not touching bone or fat seams. For brisket: one in the flat, optionally one in the point.</p>
<p><b>Is an exhaust probe at the top vent worth it?</b> Honestly: it's a nice-to-have, not a must. The exhaust gas temperature is
<b>not</b> the cooking temperature (it's usually hotter and swings with the fire), so the app never uses it to decide vent moves. It is used for
three things only: (1) a sanity check of the grate probe (a big, persistent disagreement suggests the grate probe has fallen off or is touching
metal), (2) a <i>lagging</i> fire-health hint (if the gap between exhaust and grate keeps shrinking with the vents unchanged, the fire is fading),
and (3) the post-cook chart. If you have a spare probe, use it on a second piece of meat first.</p>
</div>
<div class="card">
<h2>How the coach decides</h2>
<p>The coach is a fixed set of rules (no AI at run time), checked in this order; the first that applies wins and you see the rule's reason:</p>
<ol>
<li>No live pit reading → check the probe, don't touch the vents.</li>
<li>Lighting → both vents fully open.</li>
<li>Climbing fast with the vents wide open near the target → close both now, harder the further past it gets.</li>
<li>One vent shut (no airflow) → open both together, in time to keep the fire alive.</li>
<li>Lid open / recovering → leave it, unless the pit is clearly running away or dying.</li>
<li>Runaway (well over target and not falling) → cut the air hard, check lid latch, ash door and gasket.</li>
<li>Coming up to temperature → close the top, then the bottom, to the starting point early.</li>
<li>Settling → wait 12 minutes after any move (configurable).</li>
<li>Fire struggling after repeated opening → poke the ash, then add lump.</li>
<li>Fire dying (pit falling steadily well under target) → open the bottom.</li>
<li>Predicted 12 minutes ahead to be more than 5 °C off target → one small move, top vent first while it's the main restriction.</li>
<li>Otherwise: leave it alone.</li>
</ol>
<p>Fine control uses the smoothed rate over 5, 10 and 15 minutes, the most cautious of them, so it doesn't chase a bounce. The fast rules use the raw last two minutes.</p>
</div>
<div class="card">
<h2>Estimates are estimates</h2>
<p>Cook times come from typical hours per kg and, once the meat is on, from how fast the meat probe is rising. The stall (when the meat sits
at 65-75 °C for hours while moisture evaporates from the surface) is normal and makes any forecast uncertain. The plan is built on the
<i>slow</i> end: finishing early is easy (hold it wrapped in towels in a dry cooler for hours); finishing late isn't. If you're running late:
raise the pit to the top of the profile's range and wrap.</p>
</div>
<div class="card">
<h2>Connect the Inkbird IBBQ-4T to Home Assistant</h2>
<ol>
<li>In the <b>Smart Life</b> app (not the Inkbird app) add the device as <b>“Food Probe (Wi-Fi)”</b>, so it becomes a Tuya device.</li>
<li>Get its <b>local key</b> from the Tuya IoT developer platform (link your Smart Life account to a cloud project; the device details show the local key).</li>
<li>Install <b>LocalTuya</b> in Home Assistant (HACS) and add the device with its id, IP and local key.</li>
<li>The probe temperatures arrive as Tuya data points. On many units all four probes come packed in <b>DP 107</b> as a base64 string
(4 bytes per probe, little-endian, value/100 = °F; -0.1 means unplugged). Others expose a number in °F × 0.01. Map each entity in
<a href="#/settings">Settings → Home Assistant</a> and pick the matching “Value is” option; for DP 107 set the probe index 0-3.</li>
<li>Press <b>Test connection</b>, then start a cook with “Home Assistant” as the source.</li>
</ol>
<p>The README has the details. Until then: use <b>Type them in</b> and copy the numbers from the Inkbird app every 10-15 minutes.</p>
</div>
<div class="card">
<h2>Phone tips</h2>
<p>Add the app to your home screen. The screen stays awake on the cook page where the browser allows it (needs HTTPS; see the README).
Lock-screen alerts from a web page are limited, so for alarms you can't miss, set up the Home Assistant notify service in Settings.</p>
</div>`;
