# Interface artwork

The dashboard uses `citadel.jpg` and nine transparent `*-emblem.png` illustrations. The built-in OpenAI image generation tool created the banner and a single item atlas. The atlas was separated into transparent sprites. Native GTK and Cairo render all text, frame ornaments, selection states, hit targets and Phase 2 symbols. The same illustrations are used on cards and on the wheel.

## Banner prompt

Original dark fantasy game illustration for the wide upper banner of a Path of Exile 2 companion dashboard, cinematic landscape format. Ruined mountain citadel with an ancient orrery on the right catching a narrow shaft of pale amber light, smouldering bronze, deep blue slate mountains and fog, exquisitely engraved metalwork, gritty painterly environmental art. Left third dark atmospheric negative space for a native title. Fill frame edge to edge. No lettering, UI elements, borders or watermark.

## Item atlas prompt

Create one 3-column by 3-row square texture atlas of nine separate dark fantasy inventory illustrations, same-sized square cells, exact even spacing. Each item centered with generous padding, black background seamless across cells. No grid lines, typography, letters, logos or numbers. Rich painterly medieval metalwork, worn bronze highlights, jewel tones and strong silhouettes like premium ARPG inventory art. Row 1: an open gilded violet rune grimoire, a rolled campaign map with burgundy wax seal, an antique merchant balance with gold coins. Row 2: a turquoise carved stone tablet, a crimson teardrop relic in a gold filigree frame, a faceted blue waystone crystal. Row 3: a bronze hourglass glowing amber, a feather quill and leather journal, a dark green slate drawing board with chalk and brass trim. Straight-on item portraits, all nine present, luminous high contrast, no interface.

The older JPG tile crops and wheel.png are historical reference derivatives from the initial prototype.

---

# Second art run (2026-11-29): 54 emblems, 6 group banners, 9 class busts

Produced with `dev/genart.py` (see `docs/dev/art.md`) through OpenRouter. All images are original
generated illustrations; none copies or traces Grinding Gear Games artwork. The nine original emblems above
were not modified.

| Asset | Model | Request |
|---|---|---|
| Emblems, class busts | `openai/gpt-5.4-image-2` | 3x3 atlas, 2048 x 2048, magenta backdrop, style reference image |
| Banners | `google/gemini-3-pro-image` | 21:9 at 2K, centre-cropped to 1540 x 513 |

Model choice: one economy atlas was generated with each model. Gemini was brighter and cleaner but glossier
and in three-quarter view; GPT image matched the ornate, gritty, straight-on look of the original nine, so it
was used for every emblem. GPT image paints near-black shadows that cannot be separated from a black
backdrop, hence magenta.

Style reference (`--ref`): the nine original emblems composited 3x3 on flat magenta. It is not stored in the
repo; rebuild it by pasting `regex campaign vendor tablet relic waystone speedrun notes whiteboard` emblems at
290 px into 400 px cells of a 1200 px `#FF00FF` canvas.

## Emblem atlas prompt

The text sent is `genart.atlas_prompt(subjects, 3, 3, "magenta")`:

> Create one square texture atlas of 9 separate dark fantasy inventory illustrations in an exact 3-column by
> 3-row layout of same-sized square cells with even spacing. Each item is centred in its own cell, similar in
> scale, filling about 70% of the cell, with clear empty space between neighbours so no two items touch or
> overlap. The flat background is seamless across cells. Row 1: A; B; C. Row 2: D; E; F. Row 3: G; H; I. All 9
> items present, each a different object. Rich painterly dark fantasy ARPG inventory illustration, premium
> hand-painted game item art: worn engraved bronze and gold metalwork, jewel tones, strong readable silhouette,
> warm key light from the upper left with crisp bright rim light along every outer edge, luminous high
> contrast. Straight-on item portrait, the whole object visible and centred with generous empty margin.
> Background is one perfectly flat, uniform pure magenta (#FF00FF) colour with no gradient, floor, cast shadow,
> vignette, smoke, sparks, particles or glow spilling outside the object. No typography, letters, numbers,
> logos, watermark, border, frame, interface or grid lines.

Command shape: `python dev/genart.py atlas --grid 3x3 --ref styleref-magenta.png "slug: subject" x9`.

### Atlas 1, Economy

- `price-checker`: a large gold coin seen through an ornate brass jeweller's magnifying loupe
- `economy-overlay`: an ornate bronze abacus with ruby, sapphire and emerald beads
- `poe2mt-com-economy`: an antique bronze world globe on a stand encircled by a ring of gold coins
- `inventory-value`: an open leather adventurer's satchel overflowing with gems and gold coins
- `stash-overlay`: an iron-bound wooden treasure chest with its lid open and gold glinting inside
- `investment`: three rising stacks of gold coins beside a tied leather coin purse
- `heatmap`: a square bronze tray holding a four by four grid of enamel tiles coloured from cold blue through violet to hot orange
- `item-trade-links`: two interlocked heavy gold chain links, one set with a sapphire
- `custom-trade-links`: blacksmith tongs gripping a single red-hot glowing chain link

### Atlas 2, Crafting

- `crafting`: a blacksmith's hammer resting on a dark iron anvil with a glowing orange ingot
- `community-crafts`: a bronze guild shield bearing a crossed hammer and tongs, hung with a teal ribbon
- `instilling`: a small faceted glass vial of glowing golden liquid tipping one drop onto a gold amulet
- `well-of-souls`: a round carved stone well brimming with swirling teal spectral soul light
- `item-info`: a half-unrolled blank parchment scroll radiating pale blue light with a jewelled gold ring resting on it
- `rune-rewards`: (cell replaced, see single emblems below)
- `ritual-loot`: a dark ritual offering bowl of blood-red liquid on a horned skull pedestal with two lit black candles
- `loot-filter`: (cell replaced, see single emblems below)
- `revealed-mods`: a crystal ball swirling with violet arcane light, held in a bronze dragon-claw stand

### Atlas 3, Progression A

- `build-character`: an ornate knight's helm with crimson plume above a gilded steel breastplate
- `quick-upgrade`: an upright gleaming steel sword with golden wings spreading from its hilt and an emerald pommel
- `compare-item`: two crossed swords, one rusted plain iron, one gleaming gold with a ruby guard
- `build-planner`: a round brass astrolabe disc inlaid with a web of small glowing gold nodes joined by fine lines
- `ascendancy`: a radiant spiked golden crown set with crimson gems
- `campaign-overlay`: a brass explorer's compass with a ruby needle, lid open
- `alt-leveling`: a pair of worn leather traveller's boots with bronze buckles and small feathered wings at the heels
- `atlas`: an ancient round stone map device disc with concentric bronze rings and glowing blue star constellations
- `farming`: a harvest scythe crossed behind a bound sheaf of golden wheat

### Atlas 4, Progression B and Workspace

- `gamble`: two carved bone dice with red pips tumbling over a few gold coins
- `gear`: an ornate steel kite shield with gold trim and a longsword and battle axe crossed behind it
- `stronghold`: a dark stone fortress watchtower with glowing amber windows and a tattered crimson banner
- `guide-library`: a stack of three old leather-bound tomes with a silk bookmark ribbon and a lit candle on top
- `keyboard`: four chunky blank bronze-and-ivory keycaps arranged like arrow keys on a small engraved bronze plate
- `scroll-click`: a fantasy artifact shaped like a computer mouse, carved ivory and brass with a glowing blue scroll wheel
- `customize-ui`: a wooden painter's palette with jewel-bright pigments and a brass-ferruled brush
- `multitool-tips`: a glowing brass oil lantern with amber glass panes
- `player-card`: an upright gold-framed heraldic portrait card showing a hooded hero silhouette, with a small crest at the bottom

### Atlas 5, Community and shell

- `service-board`: a wooden tavern notice board with blank parchment notices pinned by a dagger and iron nails
- `mtx-hideouts`: a cosy miniature hideout, a stone archway with a round wooden door, hanging lantern, violet banner and potted fern
- `1-0-copium`: a corked glass alchemy canister full of luminous green mist with a brass breathing mask attached by a hose
- `favourites`: a five-pointed star medallion of polished gold with an amber gem at its centre
- `assistant`: a brass clockwork automaton owl head with glowing blue crystal eyes
- `settings`: three interlocking bronze cogwheels, the largest with a sapphire hub
- `tips`: a glowing yellow crystal held in a brass filament cage like a fantasy idea bulb
- `onboarding`: (cell replaced, see single emblems below)
- `hotkeys`: one large bronze keycap with a glowing lightning bolt engraved on its top face

### Atlas 6, spares for likely destinations

- `characters`: three small bronze hero statuettes on one base, an armoured warrior, a robed sorceress and a hooded archer
- `passive-tree`: (cell replaced, see single emblems below)
- `atlas-tree`: a dark twisted tree whose branches carry glowing blue faceted crystals, roots gripping a stone disc
- `changelog`: a tall parchment scroll unrolled between two wooden rollers with a red wax seal and faint abstract ink strokes
- `backup`: a heavy iron strongbox with a brass padlock and a glowing blue crystal set in its lid
- `currency-flipping`: a gold coin and a silver coin joined by two curved bronze arrows forming a circle between them
- `trade-links`: a short chain of three gold links ending in a gold coin pendant
- `search`: an extended brass spyglass telescope with leather grip
- `notifications`: a bronze hand bell with an engraved rim and wooden handle

### Single emblems (replacing rejected atlas cells)

`python dev/genart.py emblem <slug> "<subject>" --ref styleref-magenta.png`; the prompt is
`"One single dark fantasy inventory item illustration: <subject>. "` plus the same style paragraph.

- `loot-filter`: a bronze alchemist's sieve funnel on a small stand, its bowl a solid bronze plate pierced with round holes, holding large cut gems while fine gold dust pours from the spout into a bronze dish below. (Rejected cell: a wire-mesh sieve, the magenta backdrop showed through the mesh.)
- `onboarding`: an ornate antique golden door key with a simple two-notch rectangular bit, a winged bow set with a small ruby, and a crimson ribbon tied around its shaft. (Rejected cell: the key bit read as a letter E.)
- `rune-rewards` (review pass, same day): three rough chiselled grey rune stones stacked in a pyramid, each carved with one simple abstract geometric groove glowing orange: a spiral, a circle crossed by a single line, and three parallel wavy lines; purely ornamental marks that resemble no alphabet letter or digit. (Rejected cell: the angular runes read as the letters Z and K and a delta.)
- `passive-tree`: an ancient gnarled bronze-barked tree with a thick trunk and a few stout bare branches, each branch ending in a large glowing golden orb, compact rounded silhouette without thin twigs. (Rejected cell: hair-thin twigs kept a pink tint from the backdrop.)

## Group banners (`artwork/banners/<group>.jpg`)

Each prompt is the scene below followed by `genart.BANNER_STYLE`:

> Original dark fantasy game illustration for the wide upper banner of a Path of Exile 2 companion dashboard,
> cinematic ultra-wide landscape format. Gritty painterly environmental art, smouldering bronze and amber
> light, deep blue slate shadows and fog, exquisitely detailed. The subject sits in the right half; the left
> third is dark atmospheric negative space for a native title. Fill the frame edge to edge. No lettering, UI
> elements, borders or watermark.

- `economy` (second take; the first had rune-like marks): A torch-lit merchant's treasure vault on the right: heaps of gold coins, an antique brass balance, iron strongboxes and plain softly glowing amber glass orbs on a carved stone counter, warm light through an arched iron grate. The left side is only dark fog and bare rock, with no glowing marks. No runes, glyphs, symbols or writing anywhere, not on the walls, orbs or coins
- `crafting` (second take, same reason): A shadowy ancient forge workshop on the right: a glowing anvil with hammer, hanging tongs, a plain scarred wooden workbench strewn with cut gems and glass vials, molten orange light and a few drifting embers. No runes, glyphs, symbols or writing anywhere
- `progression`: A lone armoured exile seen from behind climbing a colossal ruined stairway toward a radiant golden shrine statue high in storm-wrapped mountains on the right
- `community`: A lantern-lit exile encampment at dusk on the right: tattered crimson banners, a campfire, hooded travellers trading beside a wooden notice board beneath broken aqueduct arches
- `workspace`: A scholar's cluttered desk in a ruined tower on the right: open leather journal with quill, bronze hourglass, rolled maps, brass instruments and a guttering candle, moonlit window behind
- `regex`: An ancient vaulted library on the right: a giant open grimoire on a bronze lectern with abstract violet glowing glyph-light rising from its pages, towering shelves fading into darkness

## Class busts (`artwork/classes/<class>.png`)

One 3x3 atlas, same model, backdrop and style paragraph, cut with `--suffix "" --despill full`. Each subject
starts "head-and-shoulders bust portrait, facing three-quarters, cut off cleanly below the chest, of":

- `warrior`: a scarred burly warrior with braided beard, heavy fur-trimmed iron pauldrons and a great mace over his shoulder
- `ranger`: a sharp-eyed female ranger with a green hood, leather armour, a longbow and quiver on her back
- `huntress`: a fierce tribal huntress with braided auburn hair, bone and feather ornaments, a spear and round buckler
- `sorceress`: a regal sorceress with a tall bronze circlet, deep blue robes and a staff crackling with ice and lightning
- `witch`: a pale sinister witch in a dark horned headdress and tattered black robes, a green-flamed skull floating at her shoulder
- `monk`: a lean shaven-headed monk with a blindfold wrap, prayer beads, sleeveless robes and a quarterstaff
- `mercenary`: a grizzled mercenary in a battered kettle helm and gambeson holding a heavy crossbow
- `druid`: a wild bearded druid crowned with antlers and leaves, a bear pelt cloak and a gnarled wooden talisman
- `exile`: an anonymous exile in a ragged hooded cloak, face lost in shadow, a rusted sword hilt at the shoulder (generic fallback for an unknown or future class)

These are generic archetype paintings, not likenesses of the game's character models. The eight named classes
are the ones a web search on 2026-11-29 showed as playable in early access (the original six, Huntress from
Dawn of the Hunt, Druid from 0.4.0). The search found no source dated near that day, so later additions are
not ruled out; a tool that meets an unlisted class should fall back to `exile.png`.

No ascendancy portraits exist yet. Review pass, 2026-11-29: https://poe2db.tw/us/Ascendancy_class lists 12
classes and these 22 ascendancies (plus the Lich variant Abyssal Lich), which is the list to paint from:
Ranger: Deadeye, Pathfinder. Huntress: Amazon, Spirit Walker, Ritualist. Monk: Martial Artist, Invoker,
Acolyte of Chayula. Witch: Infernalist, Blood Mage, Lich. Sorceress: Stormweaver, Chronomancer, Disciple of
Varashta. Warrior: Titan, Warbringer, Smith of Kitava. Mercenary: Tactician, Witchhunter, Gemling
Legionnaire. Druid: Oracle, Shaman. The same page lists Shadow, Marauder, Duelist and Templar with no
ascendancies; they have no bust here and fall back to `exile.png`.
Sources: https://www.exitlag.com/blog/path-of-exile-2-classes/ , https://www.exitlag.com/blog/poe2-classes/ ,
https://mobalytics.gg/blog/path-of-exile/12-classes-and-36-ascendancies/

## Post-processing

`genart.cut_atlas` / `make_emblem`: backdrop measured from the frame, flood-keyed from the border, enclosed
backdrop gaps opened, edge alpha ramped and un-mixed from the backdrop colour, magenta de-spilled on the rim,
strays dropped, trimmed, longest side scaled to 94 % of a 512 px transparent square. Proof sheets
(`genart.py sheet`, tile colour and mid-grey) and `genart.py check` were reviewed for every file.

## Second review pass (2026-11-29)

All 63 emblems, 9 busts and 6 banners re-checked on the tile-colour and mid-grey proof sheets and with
`genart.py check`; nothing needed regenerating, so no new images were requested in this pass. The image
model list was re-read live from `GET /api/v1/models` the same day; both models above are still listed.

## In-game launcher

`game-launcher.png` was generated with the built-in image generation tool, trimmed to its alpha bounds and resized for the pointer-only overlay.

Prompt used

> One original dark-fantasy ARPG HUD icon, designed as a tiny persistent desktop overlay launcher, transparent background. A forged antique brass octagonal medallion with thick sharp silhouette, deep charcoal obsidian center housing a single bright ember orange angular compass-star rune, tiny weathered silver bevels, subtle etched gold rim. Inspired by gothic action RPG inventory materials, visually original, no existing game symbols. Simple strong centered geometry with bold glow standing out at 42 pixels. Object fills square with minimal padding. No letters, no words, no shadow outside the icon, no other objects.
