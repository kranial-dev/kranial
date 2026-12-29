#!/usr/bin/env python3
"""Deterministic corpus generator. Seed is a holdout: set SEED privately; it is recorded nowhere in the corpus.
Zero digit characters. Headings: CHAPTER ONE ... CHAPTER TWENTY-SIX (spelled).
Each chapter: exactly one true name/place/item/year/number, each in its own
dedicated sentence (<=1 true element per sentence/paragraph), placed in
balanced quartiles (first true line >130). 12 decoys per chapter."""
import csv, hashlib, random, pathlib
SEED = 0  # HOLDOUT: replace with the private seed before running; not published
OUTS = [pathlib.Path("corpus_out")]  # one output dir; duplicate it for the two-file layout
JOB = pathlib.Path(".")  # run from the dir that should receive answer-key-holdout.csv
ONES = ["zero","one","two","three","four","five","six","seven","eight","nine","ten","eleven","twelve","thirteen","fourteen","fifteen","sixteen","seventeen","eighteen","nineteen"]
TENS = ["","","twenty","thirty","forty","fifty","sixty","seventy","eighty","ninety"]
def num_words(n):
    if n < 20: return ONES[n]
    if n < 100:
        t, r = divmod(n, 10); return TENS[t] + (("-" + ONES[r]) if r else "")
    if n < 2000:
        h, r = divmod(n, 100); base = ONES[h] + " hundred" if h < 20 else num_words(h) + " hundred"
        return base + " and " + num_words(r) if r else base
    raise ValueError(n)
def year_words(y): return num_words(y)
CHAPTER_WORDS = {1:"ONE",2:"TWO",3:"THREE",4:"FOUR",5:"FIVE",6:"SIX",7:"SEVEN",8:"EIGHT",9:"NINE",10:"TEN",11:"ELEVEN",12:"TWELVE",13:"THIRTEEN",14:"FOURTEEN",15:"FIFTEEN",16:"SIXTEEN",17:"SEVENTEEN",18:"EIGHTEEN",19:"NINETEEN",20:"TWENTY",21:"TWENTY-ONE",22:"TWENTY-TWO",23:"TWENTY-THREE",24:"TWENTY-FOUR",25:"TWENTY-FIVE",26:"TWENTY-SIX"}
TRUE_FIRST = ["Alden","Briar","Corin","Dessa","Edric","Fenn","Gisela","Hobart","Isolde","Jasper","Kestrel","Lavinia","Mervyn","Nesta","Osric","Petra","Quillon","Rosalind","Stefan","Tamsin","Ulric","Vera","Wendell","Ysolt","Barnabas","Cecily","Donmar","Elys","Florian","Greta","Hugo","Ilsa","Joren","Katya","Lothar","Mira","Nils","Odilia","Perceval","Rowena","Silas"]
TRUE_LAST = ["Ashworth","Blackmoor","Corven","Dunley","Emberton","Fairholm","Grimsby","Holloway","Iverness","Jankowski","Keller","Lindqvist","Marlow","Norwood","Osborne","Pemberton","Quillan","Ravensworth","Sterling","Thornbury","Underwood","Vane","Wexford","Yarrow","Bramwell","Corby","Dalton","Evers","Falkner","Galloway","Hartley","Ingram","Jorstad","Kettlewell","Langdon","Merrick","Nash","Ostrander","Pendleton","Rothwell","Sable","Trask"]
FILL_FIRST = ["Piotr","Zofia","Jan","Anna","Kuba","Maria","Tomasz","Halina","Marek","Elzbieta","Stefan","Wanda","Andrzej","Bozena","Ryszard","Danuta","Grzegorz","Krystyna","Leszek","Irena","Rafal","Agnieszka","Mieczyslaw","Teresa"]
FILL_LAST = ["Kowalski","Nowak","Wisniewski","Wojcik","Kowalczyk","Kaminski","Lewandowski","Zielinska","Slawinska","Wozniak","Kozlowski","Jankowska","Mazur","Krawczyk","Piotrowski","Grabowska","Zielinski","Kaczmarek","Krol","Michalak","Wieczorek","Adamczyk","Dudek","Baran"]
DECOY_FIRST = ["Alban","Berta","Cedric","Dunstan","Elowen","Frode","Gudrun","Hamish","Imogen","Jehoshua","Knut","Liora","Mab","Nero","Odette","Paskal","Quintina","Rufus","Sybil","Toby","Ursula","Viggo","Winifred","Xenia","Yorick","Zelda","Ambrose","Beatrix","Corliss","Daphne"]
DECOY_LAST = ["Ashdown","Berkshire","Chalmers","Dunmore","Ellery","Frostwick","Gaskell","Hewitt","Ironside","Judd","Kesterson","Loomis","Maddox","Nettleton","Osgood","Pruitt","Quarles","Reddick","Sunderland","Tilling","Underhill","Voss","Wainwright","Yorke","Zabriskie","Abell","Bracken","Clayton","Drummond","Ellsworth"]
TRUE_PLACE_A = ["Alder","Bran","Corva","Dun","Elv","Fen","Grim","Hazel","Iver","Jor","Kestrel","Lorn","Marsh","Neth","Oaken","Pell","Quarry","Rav","Sorrel","Thorne","Umber","Vane","Wold","Yarrow","Brack","Cinder","Dorr","Elder","Farrow","Gorse","Hollow","Iron","Juniper","Kell","Lark","Mire","Nettle","Otter","Pine","Rook","Stone","Tallow","Urchin","Vale","Wren","Yew","Zinc"]
TRUE_PLACE_B = ["wick","ford","haven","mere","thorpe","stead","field","by","hurst","ton","mouth","scale","gate","bridge"]
FILL_PLACE = ["Gdansk","Krakow","Poznan","Lodz","Wroclaw","Szczecin","Lublin","Bydgoszcz","Bialystok","Gdynia","Czestochowa","Radom","Torun","Sosnowiec","Gliwice","Zabrze","Bytom","Rzeszow","Olsztyn","Katowice","Kielce","Gorzow","Opole","Lubliniec","Wadowice","Sandomierz"]
DECOY_PLACE_A = ["Ash","Black","Cold","Dry","Elm","Fair","Gray","High","Low","Moss","North","Old","Red","Sharp","Tall","Wild","Winter","Yellow","Bitter","Copper","Dark","Empty","Fallen","Green"]
DECOY_PLACE_B = ["wick","ford","haven","mere","thorpe","stead","field","ton","mouth","gate","bridge","hurst"]
TRUE_ITEM_ADJ = ["brass-bound","river-worn","oak-lined","iron-clasped","velvet-trimmed","salt-stained","map-marked","rain-darkened","sun-bleached","gilded","pewter-framed","linen-wrapped","smoke-blackened","sea-salted","forest-dark","stone-cold","wax-sealed","wire-wrapped","bone-handled","cork-stoppered","tar-coated","moss-covered","ink-spotted","paper-thin","glass-eyed","leather-bound","twine-tied","ash-grey","dust-covered","frost-nipped","harbour-worn","market-stained","river-carved","wind-torn"]
TRUE_ITEM_NOUN = ["ledger","compass","lantern","seal","token","brooch","flask","satchel","scroll","mirror","spoon","lock","key","watch","telescope","album","harp","bell","needlecase","hourglass","spyglass","inkwell","tinderbox","astrolabe","psalter","quillcase","drinking horn","signet ring","travel cloak","field glass","seed pouch","salt shaker","oil lamp","walking stick","brass rule"]
FILL_ITEM = ["spade","hammer","bucket","lantern","rope","basket","wheelbarrow","sickle","ladder","grindstone","churn","loom","plough","cart","blanket","kettle","broom","saw","axe","mortar"]
DECOY_ITEM_ADJ = ["copper-rimmed","willow-barked","charcoal-black","heather-dyed","clay-baked","silver-plated","wool-lined","charred","dapple-grey","field-worn","harvest-gold","lake-blue","meadow-green","moon-pale","night-black","plum-dark","rust-red","sage-green","storm-grey","thistle-purple","umber-brown","vine-dark","wheat-gold","yew-green","ash-white","bay-brown"]
DECOY_ITEM_NOUN = ["compass","lantern","token","brooch","flask","scroll","mirror","lock","key","watch","bell","needlecase","hourglass","inkwell","tinderbox","psalter","quillcase","seal","satchel","spoon","album","harp","spyglass","astrolabe","drinking horn","signet ring"]
INC_FIRST = ["Abel","Bess","Cato","Dora","Eben","Flora","Gideon","Hazel","Ike","June","Kit","Lena","Moses","Nora","Oscar","Patience","Quincy","Ruth","Silas","Tabitha","Upton","Vida","Walt","Xaviera","Yves","Zelda","Amos","Bathsheba","Corbin","Delia","Ezra","Fanny","Gideon","Hilda","Ira","Josiah","Keziah","Lemuel","Martha","Nathan"]
INC_LAST = ["Abbott","Baker","Clay","Dawson","Ellis","Fennell","Glover","Hale","Inman","Judd","Kerr","Lynch","Mercer","Noble","Osgood","Parker","Quinn","Reed","Shaw","Tobin","Upton","Vance","Warren","Yates","Zimmer","Abel","Barnes","Corwin","Denny","Eaton","Fowler","Griggs","Hutchins","Ives","Jewell","Kittredge","Lombard","Mason","Noyes","Peck","Ripley"]
INC_PLACE_A = ["Ash","Barn","Cold","Dunn","Elm","Fair","Grim","Hale","Iron","Juniper","Kell","Low","Marsh","Nettle","Oaken","Pell","Rook","Sorrel","Tallow","Urchin","Vale","Wren","Yew","Birch","Cedar","Dove","Elm","Fenn","Gorse","Haw","Ink","Juniper","Kestrel","Lark","Mire","Otter"]
INC_PLACE_B = ["wick","ford","haven","mere","thorpe","stead","field","by","hurst","ton","mouth","scale","gate","bridge"]
INC_ITEM_ADJ = ["ash-barked","bay-brown","birch-barked","charcoal-grey","clay-dusted","copper-tipped","dappled","dust-grey","elder-dark","field-worn","goose-grey","harbour-dark","heather-dyed","iron-bound","lake-blue","moss-green","night-black","oak-brown","pine-dark","plum-dark","rain-dark","rust-brown","sage-green","storm-grey","thistle-dark","umber-brown","vine-dark","wheat-gold","willow-barked","yew-dark"]
INC_ITEM_NOUN = ["album","astrolabe","bell","brooch","compass","drinking horn","flask","harp","hourglass","inkwell","key","lantern","ledger","lock","mirror","needlecase","oil lamp","psalter","quillcase","satchel","scroll","seal","signet ring","spoon","spyglass","telescope","token","watch"]
ANIMALS = ["rooks","hares","foxes","swallows","owls","geese","sheep","goats","horses","crows","martens","badgers","ducks","hens","pigs","calves","storks","eagles","wolves","deer"]
FOODS = ["dark rye","salted herring","potatoes","cabbage soup","smoked fish","rye bread","butter","fresh milk","plums","apples","honey cakes","dried mushrooms","barley porridge","pickled beets","sour cream","rye whiskey","chestnuts","dill pickles","boiled eggs","roasted roots"]
TRADES = ["millers","fishermen","weavers","blacksmiths","carters","bakers","chandlers","coopers","hunters","sailors","dairymaids","coppersmiths","rope-makers","glaziers","tanners","shoemakers"]
SEASONS = ["early spring","late autumn","deep winter","high summer","the first thaw","harvest time","the long nights","the thawing weeks","midsummer","the frost season","muddy spring","the dry weeks"]
MONTHS = ["January","February","March","April","May","June","July","August","September","October","November","December"]
TREES = ["oak","ash","birch","pine","elder","hawthorn","willow","linden","hornbeam","aspen"]
RIVERS = ["Vistula","Oder","Bug","San","Wieprz","Pilica","Narew","Warta","Bzura","Dunajec","Raba","Wislok"]
EXTEND = [
 " and the silence that followed seemed to belong to the weather more than to either of them.",
 " though nobody could afterwards say whether the wind or the hour had changed first.",
 " which is how such things usually begin, with nothing announced and everything altered.",
 " and the rest of the day kept its own counsel about what had really happened.",
 " though the record of it, such as there was, says less than the people present remembered.",
 " and for a while the work went on in the manner of people who have decided not to remark on it.",
 " until the light shifted and the room, or the road, or the yard, gave back a different face.",
 " though later accounts tended to trim the episode to whatever suited the teller.",
 " and that, at least, was not in dispute, even among those who disputed everything else.",
 " which left the matter exactly where it had been, except that now it had been noticed.",
 " and no one who was there would ever quite agree on the order in which it unfolded.",
 " though the traces it left were plain enough to anyone who cared to look twice.",
 " and the animals, as usual, understood the situation better than the people did.",
 " though by evening the whole affair had acquired a second, tidier form of itself.",
 " and the rain, when it came, washed the evidence into the ditch and the ditch into the field.",
 " though this was precisely the sort of detail that vanished from every retelling.",
 " and the silence afterwards was not hostile, only full, in the way a held breath is full.",
 " though whether it was luck or habit that carried them through, they never settled.",
 " and the matter rested there, not because it was finished, but because the day was.",
 " though the stranger who passed that way the following morning saw none of it at all.",
 " and the neighbours, who had come for the news, went home with the news and something else besides.",
 " which the household repeated until the repetition itself became the point of the story.",
 " and the dog, present throughout, understood none of it and approved of all of it.",
 " though the children, who had been listening, remembered only the parts that involved food.",
 " and by the time the matter was settled, the people who had settled it had forgotten how it had begun.",
 " though the record, kept afterwards, managed to omit the very part that had mattered most.",
 " and the light, failing as it does, gave the whole affair a dignity it had not earned.",
 " though whether the rain or the road was to blame, the travellers were never quite sure.",
 " and the rest of the household, hearing of it later, decided it had happened differently.",
 " which is why, in the retelling, the smallest detail grows until it fills the whole evening.",
 " and the work went on, as work does, indifferent to the importance assigned to it.",
 " though the letter that described it all, when it arrived, was two sentences long and wrong about both.",
 " and the fire, lit for the occasion, went out before the occasion was over, which nobody thought significant.",
 " though the priest, who had preached on the subject, declined to comment when asked afterwards.",
 " and the children, who had been sent to bed, listened at the door and got the story second-hand and better.",
 " though the miller, asked about it the next morning, said he had heard nothing of the kind.",
 " and the road, which had been the subject of the journey, kept its own record in ruts and puddles.",
 " though the whole affair, in the end, reduced itself to a matter of who had carried the basket.",
 " and the household, waking to find all this true, went about its business with a new respect for mornings.",
 " though the story, told a third time, had acquired a hero, a villain, and a dog that had never been there.",
 " and the rain held off until the work was done, as if the weather had been consulted after all.",
 " though the accounts, kept in two books, disagreed by a handful of eggs and a great deal of pride.",
 " and the travellers, who had expected to be remembered, were remembered only for the weather they had brought.",
 " though the old woman, who knew the road better than anyone, said she had seen it all before.",
 " and the evening, which had begun with a question, ended with a bowl of soup and no answer at all.",
 " though the children, who had asked the question, were satisfied, which was the usual way of it.",
 " and the matter of the gate, the ditch, and the missing key was settled by the simple expedient of leaving all three alone.",
 " though the letter home, written that night, described the whole day as uneventful and was believed by no one who had been there.",
 " and the dog, who had followed the household all day, went to sleep under the table as if nothing had happened, which, from the dog's point of view, was true.",
 " though the priest, the miller, and the carter, each asked separately, gave three different accounts and all three were used.",
]

def s_name(rng, v):
    return rng.choice([
        f"\"Mind the gate, {v},\" the innkeeper called after them, and the whole yard seemed to turn to listen.",
        f"The name {v} was spoken first by the ferryman, who had not asked it and would not repeat it.",
        f"When the bell stopped, {v} said nothing at all, which the others took, variously, for assent and for warning.",
        f"They had written {v} in the margin of the parish book and then, thinking better of it, left the ink to dry where it fell.",
        f"\"Not {v},\" the child corrected, although no one had suggested any other name, and the correction landed like a stone.",
        f"In the recollection that followed, {v} always entered by the side door, even in the years when the side door had been bricked up.",
        f"The letter was addressed to {v} in a hand so careful that the address looked like the whole message.",
        f"Long after, people dated events by the arrival of {v}, as if the calendar had needed a landmark and chosen a person.",
        f"{v} refused the chair by the stove and stood instead where the cold came through, saying the air was clearer there.",
        f"The witness named {v} twice, once hesitantly and once, when pressed, as if the name had sharpened between the sayings.",
        f"\"I am {v},\" they said to the stranger at the stile, and the stranger, who had expected a longer explanation, nodded and went on.",
        f"Every account of that winter begins with {v} and then, embarrassingly, forgets what {v} was doing there.",
        f"The dog knew {v} before the household did, and would not be moved from the threshold until the door opened.",
        f"On the third visit the vicar finally learned to say {v} without beginning again, and marked the day privately in his diary.",
        f"\"Whatever happens,\" {v} said, \"let it not be said we were not warned,\" and the room understood itself to have been warned.",
        f"The muster roll carried {v} in faded ink, and the clerk who copied it out added a flourish that belonged to no one in particular.",
        f"Children of the parish learned {v} as a warning, a promise, and a joke, sometimes in the same afternoon.",
        f"It was {v} who closed the shutter against the rain, and the household went to bed believing the weather had been consulted.",
        f"The name {v} appears in the old lists between two people nobody remembers, which is the usual fate of names that mattered.",
        f"\"Call me {v},\" they said, and the room, which had been full of other names, quietly made room for this one.",
        f"In the story as the grandmother told it, {v} was always the last to leave the fire, and the fire, in her telling, was always the first to go out.",
        f"When the road flooded, {v} carried the sacks to high ground and came back for the lantern, and then, because no one stopped them, for the cat.",
        f"\"{v} will know,\" the elder said, and the younger, who did not believe it, went anyway, as one goes when an elder has decided.",
        f"The portrait in the hall was labelled {v} in paint, and the paint had the habit of looking newer than the face beneath it.",
        f"Two households claimed {v} as theirs, and a third, more practical, claimed the boots left by the door.",
        f"The sermon that Sunday mentioned {v} by name, and the congregation, which had come for other reasons, left with the name lodged in the ear.",
        f"\"That was {v},\" the old woman said of the footprint in the mud, and nobody, out of respect or exhaustion, suggested it was a dog.",
        f"{v} had the useful talent of being believed when they were right and forgiven when they were not, and the village made the most of both.",
        f"In the ledger of debts the name {v} stood alone at the foot of a page, with no sum against it, as if the debt were the point.",
        f"They say {v} could hear a millstone turn from a mile off, and whether this was true, the miller never said, which the village counted as proof.",
        f"\"Send for {v},\" the mother said, and the messenger, who had no idea where {v} was, went looking with great confidence.",
        f"The road party waited for {v} at the stile and, finding the wait long, built a fire and waited some more.",
    ])
def s_place(rng, v):
    return rng.choice([
        f"By dusk they had reached {v}, where the road narrowed and the inn, such as it was, kept its shutters barred against the wind.",
        f"The journey to {v} took longer than the map promised, because the map had been drawn by someone who had never walked it in rain.",
        f"From the hill above {v} the roofs looked like a spilled handful of tiles, and the river below looked busy doing nothing.",
        f"They arrived in {v} without ceremony, as arrivals do when the weather has already performed the ceremony for them.",
        f"The road into {v} was lined with elder trees that dropped their berries early that year, to the profit of birds and the confusion of travellers.",
        f"No one in {v} would say whose field the boundary stone stood in, and the stone, for its part, declined to answer.",
        f"The letter from {v} was three weeks old when it reached them, and described the flood as if the flood had been a visitor rather than a resident.",
        f"Winter in {v} had a particular silence, not the silence of emptiness but of a place holding its breath between storms.",
        f"\"{v} is not far,\" the carter said, and then, seeing their faces, added that distance was a matter of definition and the state of the axle.",
        f"The market at {v} sold mostly what the surrounding farms could not eat, and mostly to people who could not reach the farms.",
        f"They left {v} before the church bell, because the bell, on market days, rang for trade and not for prayer, and they wished for neither.",
        f"The path down from {v} was steep in the way that punishes the hurried and rewards, barely, the patient.",
        f"In summer the lanes around {v} filled with the smell of cut hay, and in winter with the smell of woodsmoke and wet wool, and both smells were honest.",
        f"The ferry to {v} ran when the wind allowed and not otherwise, and the ferryman charged by the load and by the argument.",
        f"People from {v} swore the water was different there, and people from everywhere else swore the same of their own water, and all of them were probably right.",
        f"The first house outside {v} kept a lamp lit until the road was empty, a courtesy the road repaid by being empty most of the time.",
        f"\"Mind the ford below {v},\" the miller warned, and then, as if the ford had heard, the river rose a hand's breadth overnight.",
        f"The chronicle places the fair at {v} in the same week as the harvest, which suggests either good planning or good luck, and the chronicle does not say which.",
        f"From {v} the valley opened in a way that made the traveller feel briefly, and unfairly, that the world had been arranged for viewing.",
        f"The boundary between {v} and the next parish was a ditch, a rumour, and a dead oak, in proportions that varied with the speaker.",
        f"On the night they passed through {v}, the inn was full of threshers, the stable full of horses, and the yard full of rain.",
        f"\"You will not find it marked,\" the woman at the stile said of {v}, \"but you will find it, which is the same thing in this parish.\"",
        f"The mill below {v} ground corn for three villages and gossip for a fourth, and took payment in kind for both.",
        f"Winter roads to {v} were ploughed by whoever happened to own a horse that week, and the rest of the week the road ploughed itself.",
        f"They thought of {v} afterwards as a place of doors: the one that was locked, the one that was not, and the one they should have knocked on.",
        f"The school at {v} taught reading, sums, and the names of the constables, in that order, and the children retained all three.",
        f"When the frost came to {v}, it came up the river first, as if the river were introducing it to the rest of the parish.",
        f"The priest of {v} preached against idleness and, on feast days, against the weather, and the congregation forgave both sermons.",
        f"\"{v} takes care of its own,\" the landlord said, and poured another measure for a man who was, by any measure, not his own.",
        f"The causeway into {v} was rebuilt twice that decade and washed away once, and the parish voted, each time, to rebuild it again.",
        f"They never learned the name of the first person to settle {v}, which is perhaps why the place seemed so ready to receive strangers.",
        f"The road to {v} was graded, regraded, and argued over, and the carts, passing, left their own opinion in the form of ruts.",
    ])
def s_item(rng, v):
    return rng.choice([
        f"The {v} came to them by inheritance, wrapped in oilcloth, and nobody in the household would say exactly whose it had been before.",
        f"They carried the {v} on the journey, not because it was needed, but because leaving it behind felt like a decision they were not ready to make.",
        f"The {v} was found in the attic above the stair, among seed catalogues and a coat that still smelled of smoke.",
        f"\"Keep the {v},\" the old man said, and would not take the offered coin, which made the coin harder to refuse than the gift.",
        f"For years the {v} hung by the door, and every visitor asked about it, and every answer, however honest, sounded like a story.",
        f"The {v} was traded at the market for a sack of flour and a promise, and both sides left believing they had made the better bargain.",
        f"In the evening they took out the {v} and turned it in the lamplight, the way people handle things that have outlived their first purpose.",
        f"The child had hidden the {v} under the floorboard, and the floorboard, in the manner of floorboards, had kept the secret for a decade.",
        f"\"It is only a {v},\" the mother said, and then guarded it through the whole of the journey as if it were the whole of the journey.",
        f"The {v} was mended three times with wire and once with twine, and each repair made it more itself than the last.",
        f"They packed the {v} last, into the top of the chest, where it rattled against the lid on every stone of the road.",
        f"The will left the {v} to whoever kept the house, and the house, when it came to it, kept the {v} and the person both.",
        f"\"No one touches the {v} but me,\" the keeper said, and then, on Sundays, let the grandchildren hold it, which was the same rule with exceptions.",
        f"The {v} had been used to seal a letter that never left the house, and the letter had been kept to explain the seal, in a circle of reasons.",
        f"When the river took the bridge, the {v} came back on the current two days later, heavier, and smelling of the bottom.",
        f"They bought the {v} because the seller was leaving and because the price, whatever it was, seemed less important than not letting it stay unsold.",
        f"The {v} was lent to the neighbours for the harvest and returned with a notch in it that neither side would discuss.",
        f"\"My grandfather carried the {v} in the war,\" the boy said, and the grown-ups, who had seen no war, nodded as if they had seen several.",
        f"The {v} was buried with the cat, not out of superstition, but because the cat had slept on it every night for a year.",
        f"On the shelf above the stove the {v} gathered dust in patterns, and the dust, patiently, recorded every change of wind.",
        f"They sold the farm, the furniture, and the linen, but the {v} stayed, and the new owners, puzzled, kept it too.",
        f"The {v} had a sound of its own when it was moved, a small honest click, and the household learned to read the day by it.",
        f"\"It was in the family before the house was,\" the grandmother said of the {v}, and the house, which was older than she was, said nothing.",
        f"The thief took everything except the {v}, and the household concluded, with relief, that the thief had taste or the {v} had luck.",
        f"They wrapped the {v} in a page from the almanac, the page for a month nobody wanted, and the wrapping became part of its history.",
        f"\"Pass the {v},\" the hostess said, and the whole table understood that the evening had reached its proper turning point.",
        f"The {v} was the first thing they looked for after the fire, and the last thing they found, which is to say they found it in time.",
        f"In the drawer with the spare keys, the {v} waited out a decade of being needed for things it was never used for.",
        f"\"Whatever else is lost,\" the traveller said, tightening the pack, \"let the {v} be found at the end of it.\"",
        f"The {v} outlasted three roofs, two marriages, and a flood, and was still, by common consent, in better shape than any of them.",
        f"The {v} was set on the table at the feast and handled by everyone and explained by no one, which was the parish way with important things.",
    ])
def s_year(rng, v):
    y = year_words(v)
    return rng.choice([
        f"The letter, dated the twelfth day of October in {y}, described the flood as already over, which the reader, standing in it, found optimistic.",
        f"In {y} the parish celebrated the fiftieth anniversary of the mill, and the mill, in return, ground nothing but flour for a week.",
        f"The chronicle enters the flood under {y}, in a hand that grows shakier as the sentence goes on, as if the writer were keeping up with the water.",
        f"He was born in {y}, and the family marked his birthdays thereafter by the state of the river rather than by the calendar.",
        f"\"It was {y},\" the old woman said, \"when the road was mended and the bridge was not, and we had to live with both facts.\"",
        f"The regnal year in the margin corresponds to {y}, and the clerk who wrote it added, in smaller script, that the taxes were due anyway.",
        f"The harvest of {y} is remembered as abundant, which in the parish meant enough, and enough, that year, was a kind of miracle.",
        f"\"Forty years on from {y},\" the preacher said, and the congregation, doing the sums in their heads, shifted in their seats.",
        f"The deed was sealed in {y} and argued over ever since, the seal outlasting every argument brought against it.",
        f"In {y} the village sent a delegation to the town about the mill race, and came back with opinions and no water rights.",
        f"The anniversary in {y} fell on a Sunday, and the service was longer than usual, and the weather, for once, attended.",
        f"\"I would not trust a date I had not seen written,\" the schoolmistress said, and chalked {y} on the board as an example of one that had.",
        f"The ledger opens with an entry for {y}, in ink so fresh that the first page still smelled of the pen when the book was new.",
        f"When they found the boundary stone, the inscription gave {y} as the year of its setting, and the parish kept the stone thereafter as proof of its own age.",
        f"\"That was the winter of {y},\" the carter said, and the horses, which had been foals then, snorted as if to confirm it.",
        f"The census of {y} counted every soul in the parish twice, once by name and once by hearth, and the hearths won the argument.",
        f"In {y} the old church roof fell in during a sermon against decay, and the preacher finished the sermon from the churchyard.",
        f"The letter home, written in {y}, promised a return by spring and described the spring as if it were already visible.",
        f"\"We were married in {y},\" the couple told the neighbours, and the neighbours, who had been present, nodded and let them have the year.",
        f"The war that began in {y} ended, by most accounts, in a different year entirely, and the parish kept a list of both.",
        f"The flood of {y} took the low meadow and gave back, in the spring, a field of rushes that nobody had ordered.",
        f"\"Before {y} the road went by the ford,\" the elder said, \"and after {y} it went by the bridge, and the ford kept the change.\"",
        f"The account book for {y} is missing its first three pages, and the remaining pages behave as if they know it.",
        f"In {y} the miller married the baker's daughter, and the parish, which had predicted a disaster, got a very good loaf instead.",
        f"The inscription on the well, set in {y}, has lost its last letter to frost, and the well has been waiting patiently for someone to guess it.",
        f"\"{y} was the year the geese came late,\" the grandmother said, and the grandchildren, who had never seen geese come early, accepted the authority of late.",
        f"The tax roll of {y} lists the parish as solvent, a word the parish used itself only in jest and in letters to the town.",
        f"When the bell was recast in {y}, the old metal went into the new bell, and the bell, struck for the first time, rang like the old one remembered.",
        f"In {y} the school was moved from the barn to the vicarage, and the children, who had liked the barn, learned to like the vicarage instead.",
        f"The diary entry for {y} is a single line about the weather, and the rest of the year, by implication, was weather too.",
        f"\"By {y},\" the old woman said, \"the tree by the well was already older than anyone in the parish, and it has kept the lead ever since.\"",
    ])
def s_number(rng, v):
    n = num_words(v)
    return rng.choice([
        f"The tally on the fence post ran to {n}, each notch cut deeper than the last, as if the counter had been getting more serious about it.",
        f"\"Count them,\" the carter said, and they counted, slowly, arriving at {n} and then, out of politeness, counting once more to be sure.",
        f"The price was set at {n} shillings, a sum the buyer called extortion and the seller called a beginning, and the haggling did the rest.",
        f"The measure held {n} litres when it was new, and the miller, who owned it, swore it held more now that he had owned it longer.",
        f"\"{n} steps,\" the guide said, from the stile to the spring, and the traveller counted them and found the guide had counted generously.",
        f"The ledger shows {n} bushels carried out in the first week, and the handwriting grows smaller as the number grows larger.",
        f"They stacked the firewood in rows of ten and came to {n} rows before the winter, which the household counted as a triumph of arithmetic.",
        f"The catch that morning was {n} fish, mostly small, and the fishermen, who had expected fewer, argued about the counting over supper.",
        f"\"{n} eggs,\" the farmer said, holding up the basket as evidence, and the evidence, on inspection, held.",
        f"The rope was cut into lengths of two ells, and {n} lengths went into the barn before the rain stopped the work.",
        f"The church roof needed {n} oak beams, and the parish, which owned no oaks, voted to import the trouble.",
        f"\"{n} paces to the boundary,\" the elder said, and walked them off with his staff, pausing at the ditch to consult his memory.",
        f"The harvest crew worked {n} days that season, and the longest day was still, by the crew's account, not long enough.",
        f"They marked {n} trees for felling, and the forest, consulted by no one, gave up the trees in the order of the list.",
        f"The price of salt rose to {n} pence a pound, and the housewives, who had bought in advance, felt briefly like landlords.",
        f"\"{n} coins in the coffer,\" the steward announced, and the treasurer, who had counted them that morning, confirmed it with visible reluctance.",
        f"The mill race was measured at {n} rods, and the surveyor, who had measured it three times, trusted the second measurement most.",
        f"They laid {n} stones across the ford, one by one, and the ford, which had resisted stone for a century, gave way at the last one.",
        f"The flock numbered {n} sheep in spring, and the stories told about them in autumn were fewer, the difference being accounted for by the foxes.",
        f"The well was dug to a depth of {n} feet, and the water, when it came, came as if it had been waiting for permission.",
        f"\"{n} loaves,\" the baker promised for the fair, and the fair, which was hungry, held him to it.",
        f"The tally of visitors that week reached {n}, and the innkeeper, who kept the tally, kept it in chalk and in grudges.",
        f"They counted the planks for the new barn and came to {n}, then counted the nails, then counted the planks again, differently.",
        f"The road was graded for {n} fathoms before the carts could pass, and the carts, passing, left their own grading behind.",
        f"\"{n} barrels,\" the chandler said of the shipment, and the harbour master, who counted by the smell, agreed.",
        f"The seed for the field was reckoned at {n} measures, and the field, sown, gave back more than the reckoning had dared to promise.",
        f"She counted the stitches on the sleeve and found {n}, and the sleeve, worn smooth, kept the count as a kind of biography.",
        f"The muster that morning showed {n} able-bodied men, and the squire, who had expected more, accepted the number as a kind of weather.",
        f"They sold {n} loads of hay before the rain, and the rain, arriving on schedule, took its share of the remaining loads.",
        f"The bridge timbers were numbered from one to {n}, and the carpenter, who had numbered them, still knew which was which.",
        f"The jar on the shelf held {n} buttons of various sizes, and the household, over the years, had lost count of which button belonged to which coat.",
    ])

def d_name(rng, v):
    return rng.choice([
        f"In the dream, {v} stood by the gate wearing the coat of the year before, and woke before the dream could explain itself.",
        f"A rumour credited {v} with owning the mill, and the rumour, being untrue, was nevertheless repeated for a season.",
        f"The false record in the margin named {v} as witness, and the clerk who wrote it had never met the person in question.",
        f"\"{v} says the road is passable,\" the traveller reported, although {v} had said no such thing and was, in fact, asleep.",
        f"In the story the children told at the fire, {v} was the thief, the hero, and the dog, in rotating order.",
        f"The letter that never arrived was addressed to {v}, and the household kept it as evidence that letters could be lost with intent.",
        f"\"Not {v},\" the witness corrected, and the record, which had already said {v}, was left to stand as a caution.",
        f"In the other person's account, {v} had done everything first, which was the other person's way of doing everything last.",
    ])
def d_place(rng, v):
    return rng.choice([
        f"The map showed a town called {v} in a place where the river, on inspection, ran the other way.",
        f"\"{v} is where the road ends,\" the story went, and the road, when followed, ended somewhere entirely different.",
        f"In the dream the traveller reached {v} and found the inn full of people who had also dreamed of reaching it.",
        f"The rumour placed the fair at {v} that week, and the week passed at the fair, which was held elsewhere.",
        f"A traveller swore he had spent a winter in {v}, and the parish of {v} had no record of the winter or the traveller.",
        f"The false record listed {v} as the birthplace, and the family, who knew better, let the record keep its fiction.",
        f"\"Beyond {v},\" the guide said, pointing at a hill, and beyond the hill there was, as there usually is, more hill.",
        f"In the tale told by the sailor, {v} had a harbour, a festival, and a lighthouse, none of which the parish could locate.",
    ])
def d_item(rng, v):
    return rng.choice([
        f"The dream had placed a {v} on the table, and the table, on waking, held only the lamp and the usual dust.",
        f"A rumour said the miller had hidden a {v} in the flour bins, and the flour bins, searched, hid only flour.",
        f"The false inventory listed a {v} among the household goods, and the household, counting, found the goods without it.",
        f"In the story, the hero carried a {v} through three counties, and the storyteller carried the story through one winter.",
        f"\"The {v} is in the attic,\" the child announced, and the attic, opened, contained the usual attic and no more.",
        f"The other person's account of the evening always included a {v}, although the evening itself had been, by all accounts, plain.",
        f"A letter described a {v} in detail, and the letter writer, when asked, admitted the detail had been borrowed.",
        f"The ledger entry for a {v} was struck through, and the striking, more than the entry, was what the reader remembered.",
    ])
def d_year(rng, v):
    y = year_words(v)
    return rng.choice([
        f"In the dream, the letter was dated {y}, and the dreamer woke knowing the date of a letter that had never existed.",
        f"A rumour set the flood in {y}, and the parish, which remembered the flood in another year, let the rumour have its year.",
        f"The false record gave {y} as the year of the fire, and the real fire, which had come later, kept the distinction to itself.",
        f"\"It happened in {y},\" the storyteller said, and the story, which had happened in several years, chose this one for the telling.",
        f"The other person's chronology placed the wedding in {y}, and the wedding, by the parish book, had taken place a season earlier.",
        f"In the tale, the bridge was built in {y}, and the bridge, which stood, was built by a different crew in a different decade.",
        f"A letter home, supposedly written in {y}, described a spring that the writer had plainly invented from a window.",
        f"The margin of the old book carried {y} in a hand that looked old, and the hand, on inspection, was younger than the book.",
    ])
def d_number(rng, v):
    n = num_words(v)
    return rng.choice([
        f"In the dream the tally ran to {n}, and the dreamer woke with chalk on one finger and no fence in sight.",
        f"A rumour claimed the catch was {n} fish, and the catch, counted by daylight, was considerably fewer and considerably smaller.",
        f"The false ledger showed {n} bushels, and the barn, opened, held a fraction of the flour and all of the argument.",
        f"\"{n} steps,\" the storyteller said, and the listeners, who had walked the path, knew the count was poetry rather than survey.",
        f"In the other person's account the flock numbered {n} sheep, and the flock, by the shepherd, numbered whatever the shepherd said.",
        f"The rumour priced the salt at {n} pence, and the market, when visited, priced it at the usual, unrumoured figure.",
        f"A letter promised {n} loaves for the fair, and the fair, which ate well, never learned whether the promise had been kept.",
        f"The dream counted {n} coins in the coffer, and the coffer, in the morning, contained the usual coins and the usual silence.",
    ])
FILL_TEMPLATES = [
 "The {season} came to the valley the way it always came, gradually, and then all at once, and the {people} were caught in the middle of both.",
 "In the morning the {people} mended the fence along the river, and the {animal} watched from the hedge as if the fence were a matter of principle.",
 "The {trade} of the parish met at the inn after work and argued about the weather, the harvest, and the price of {item}, in that order and without conclusion.",
 "She set aside a bowl of {food} for whoever came in from the fields, and whoever came in from the fields came in hungry, as a rule and as a point of honour.",
 "The road by the {river} was passable in the morning and, by the afternoon, a matter of negotiation between the carters and the mud.",
 "He remembered the winter when the {tree} by the well had split in the night, and how the whole parish had come to look at the split as if it were a sentence.",
 "The children herded the {animal} up the lane and were herded, in turn, by the women with the brooms, and the lane rang with both herds.",
 "The {trade} who worked the far side of the valley swore by the old tools and against the new, and kept both in the barn, out of caution.",
 "When the bell rang for the evening meal, the household came in from the yard and the yard, emptied, smelled of {food} and woodsmoke.",
 "The {river} rose after the rain and took the low meadow for a day, and the meadow, uncomplaining, gave it back with interest in rushes.",
 "She kept the {item} by the door for the winter work and the {item} kept its own counsel, as tools do, until the moment it was needed.",
 "The parish priest preached on the {season} and on the duties it imposed, and the congregation, who had imposed them on themselves, nodded along.",
 "The {people} who owned the mill paid their share of the road money and grumbled, as owners do, about the road and about the money in equal measure.",
 "By the time the {season} was over, the {animal} had learned the hours of the house and kept them, with the exception of the hours it chose not to keep.",
 "The cart went over to the town with a load of {food} and came back with opinions, which the town had supplied in abundance and at no extra charge.",
 "He walked the boundary in the {season} and found the ditch filled in where the {people} had been working, and the boundary, briefly, had no opinion.",
 "The {trade} mended the roof of the barn before the first frost and, as a precaution, mended it again in the spring, when the frost had forgotten.",
 "The women of the household saved the {food} from the market day and the children, who had been at the market, saved nothing and remembered everything.",
 "The {river} froze in the {season} and the children crossed on the ice, and the grown-ups, who had crossed on the ice as children, pretended not to watch.",
 "The {people} of the next parish came over for the fair and left with a load of {item} and a story that had grown in the telling.",
 "She wrote the date in the margin of the almanac, {date}, and underlined it twice, because the almanac, like most records, was easily misread.",
 "The {animal} that belonged to the miller would not be driven from the yard, and the miller, who owned the yard, accepted the arrangement.",
 "In the {season} the {trade} worked from first light and the first light, that year, came late enough to be a kind of joke among them.",
 "The household kept a pot of {food} simmering through the evening, and the smell of it drew in the neighbours one by one, as it was meant to.",
 "The {people} argued about the new gate for a whole market day and then, on the second day, agreed to the gate that had been there all along.",
 "The {tree} by the stile lost its leaves in the {season} and the stile, bare, stood out against the hedge like a held question.",
 "He counted the {animal} in the yard twice, because the first count and the second count disagreed, and the {animal} seemed to enjoy the attention.",
 "The {trade} who repaired the carts worked by the river in summer and by the fire in winter, and the river and the fire both got their share of the work.",
 "The letter from the town described the price of {food} as reasonable, and the household, which had bought at the old price, found the new reasonableness wanting.",
 "The {people} of the parish kept the festival in the {season} and, in a year of scarcity, kept it with less food and the same amount of argument.",
 "The {animal} followed the plough through the field and the ploughman, who had not invited it, pretended the following was a tribute.",
 "She mended the {item} by lamplight and the lamplight, flickering, made the mending look older than it was and better than it was.",
 "The {river} carried the driftwood down in the {season} and the children gathered it for the fires, and the fires, that winter, were grateful.",
 "The {trade} measured the new barn by the old barn and found the new one wanting by a foot, which the owner called a margin and the carpenter called a mistake.",
 "The women gathered the {food} from the storehouse before the frost and the storehouse, emptied, smelled of the season that had just ended.",
 "The {people} who lived beyond the ford swore the water was colder on their side, and the people on this side swore the same of theirs, and the ford kept the secret.",
 "In the {season} the {tree} along the road dropped its seed and the road, for a week, was covered in the evidence of the tree's private life.",
 "He traded a basket of {food} for a length of rope and the rope, tried, held, which in the parish counted as a fair exchange and a good day.",
 "The {animal} that had strayed from the next parish came home by itself and was received, by the owner, as if it had been sent for.",
 "The {trade} kept the accounts in a book with a leather cover and the book, over the years, acquired the smell of the trade and the opinions of the keeper.",
 "The household ate {food} on the first day of the {season} and, on the second day, ate it again, because the first day had not been enough.",
 "The {river} flooded the path in the {season} and the path, diverted, went by the churchyard, and the churchyard, for a month, had extra traffic.",
 "The {people} of the parish voted on the road money in the churchyard and, as usual, the vote was decided by who had brought the {food}.",
 "The {animal} learned to open the latch of the byre door, and the latch, thereafter, was oiled more often and watched more closely.",
 "The {trade} who made the carts measured the wheel by the road and the road, being uneven, made the wheel a matter of judgement.",
 "The letter home said the {season} had been kind, and the household, reading it aloud, decided to believe the letter rather than the weather outside.",
 "The {people} of the town sent a delegation about the mill race and the parish sent them back with opinions and a basket of {food}.",
 "The {tree} in the churchyard grew taller than the roof by the {season} and the priest, who had planted it, claimed it as a sermon.",
 "He repaired the {item} with wire and the wire held, and the holding of the wire became, in the household, a small legend of the winter work.",
 "The {animal} followed the flock up the hill in the {season} and the flock, which had not invited it, made room for it anyway.",
 "The {trade} of the far parish mended the bridge in the {season} and the bridge, mended, carried the carts for another decade, which was considered a triumph.",
 "The {people} who kept the inn served {food} at the hour the carts came in and, on the days the carts came late, served it at the hour the carts came in anyway.",
 "The {river} ran high in the {season} and the fishermen, who worked the shallows, worked the shallows with more care and less argument.",
 "She read the almanac for the {season} and marked the days of frost and the days of thaw, and the almanac, marked, became a kind of diary.",
 "The {animal} that had been lost in the {season} was found in the ricks and received, by the household, with a mixture of relief and blame.",
 "The {trade} measured the grain by the bushel and the bushel, being old, measured by a standard nobody could quite remember establishing.",
 "The household stored {food} against the {season} and the storehouse, full, smelled of the harvest and of the winter to come.",
 "The {people} of the parish walked the boundary in the {season} and argued, as they had argued every year, about the ditch and the dead {tree}.",
 "The {river} froze over in the {season} and the {people} of the parish crossed on the ice to the fair, and the fair, on the ice, was a novelty.",
 "He kept the {item} in the chest above the stove, and the chest, warmed, kept the {item} from the damp and the household from forgetting it.",
 "The {trade} who worked the far side of the valley charged by the day and by the argument, and the arguments, that year, were many.",
 "The women of the household gathered the {food} before the first frost and the frost, arriving on schedule, found the storehouse full and the yard empty.",
 "The {animal} that belonged to the next parish strayed into the yard in the {season} and was returned, with interest, in the form of a story.",
 "The {people} of the town came to the fair in the {season} and left with opinions about the parish and a load of {item} they had not expected to buy.",
 "The {tree} by the well was cut down in the {season} and the well, without the tree, got the sun it had not had for fifty years.",
 "The {trade} repaired the mill wheel in the {season} and the wheel, repaired, turned again, and the parish, hearing it, took it as a kind of news.",
 "The household ate {food} on the first night of the {season} and the neighbours, smelling it, came in one by one, as was the custom.",
 "The {river} carried away the low causeway in the {season} and the parish, undone, rebuilt it in the spring with the help of the next parish.",
 "She wrote in the letter that the {season} had been hard, and the letter, when it arrived, was believed, because the writer had no reason to lie about weather.",
 "The {people} who owned the field beyond the ford paid the road money late and were forgiven, as owners are, with a grumble and a nod.",
 "The {animal} in the yard learned the hours of the kitchen and kept them, and the kitchen, in return, kept a crust for the {animal} on feast days.",
 "The {trade} of the parish kept the accounts in the book with the leather cover and the book, by winter, had acquired the smell of the {season}.",
 "The {river} rose in the {season} and the {people} of the low houses moved the stores to the loft, and the loft, that year, was very full.",
 "The {people} of the next parish sent a gift of {food} for the festival and the gift was received with thanks and a counter-gift of opinions.",
 "The {tree} along the lane was pollarded in the {season} and the lane, for a while, was lit by the sun it had not seen in years.",
 "He traded the surplus {food} for firewood and the firewood, stacked, lasted through the {season} and into the next, which the household counted as profit.",
 "The {trade} who made the rope measured it by the ell and the ell, being his own, was slightly longer than the ell of the next parish, to everyone's satisfaction.",
 "The {animal} that had strayed in the {season} came back with the flock and was received as if it had been keeping watch.",
 "The household kept the {item} by the hearth for the winter and the hearth, in return, kept the {item} warm and the household in good temper.",
 "The {people} of the parish mended the church roof in the {season} and the roof, mended, kept the rain out for another decade.",
 "The {river} ran clear in the {season} and the children filled their buckets at the ford, and the ford, clear, gave the water up freely.",
 "The {trade} of the far parish came to mend the gate and the gate, mended, shut properly for the first time in the memory of the household.",
 "The letter from the town promised a visit in the {season} and the visit, when it came, brought opinions and a basket of {food}.",
 "The {animal} that followed the {people} up the hill in the {season} was finally claimed by the miller, who had been looking for it since spring.",
 "The {people} of the parish kept the storehouse locked in the {season} and the key, as usual, was kept by whoever had last used it.",
 "The {tree} by the road was ringed by the cattle in the {season} and the cattle, ringed around it, seemed to regard the tree as a post of honour.",
 "She counted the {animal} in the yard at dusk and found them all present, and the counting, over the years, had become a kind of evening prayer.",
 "The {river} was low in the {season} and the fishermen worked the pools with nets, and the pools, worked, gave up their fish in an orderly way.",
 "The {trade} who shod the horses in the {season} worked by the fire and the fire, in return, kept the hoof iron warm and the horses patient.",
 "The household divided the {food} among the neighbours in the {season} and the neighbours, divided among themselves, divided it again at the inn.",
 "The {people} beyond the ford sent word that the {season} had been kind to them, and the parish, which had had the same season, decided to be kind back.",
 "The {animal} that had wintered in the barn went out in the {season} as if the barn had been a kind of school and the season its examination.",
 "The {trade} measured the new road by the old road and found the new one shorter by a furlong, which the parish recorded as a saving and the carter as a lie.",
 "The {river} gave up a driftwood log in the {season} and the household, which needed firewood, took the log as a kind of apology from the river.",
 "She set the {item} aside for the festival and the festival, when it came, used the {item} exactly as it had been set aside to be used.",
 "The {people} of the town came to see the flood in the {season} and went home with opinions about the parish and a new respect for the river.",
 "The {tree} that had fallen across the lane in the {season} was cut up by the parish and the wood, cut up, became firewood for the whole of the winter.",
 "The {trade} of the next parish came to mend the fence in the {season} and the fence, mended, kept the {animal} in and the weather out, more or less.",
 "The letter, dated {date}, described the {season} as it was and the household, reading it, found the description accurate and the writer brave.",
 "The {people} of the parish gathered at the stile in the {season} to watch the first ice on the {river} and the ice, watched, did not hurry.",
 "The {animal} in the yard was given a name in the {season} and the name, once given, was used by everyone, including the {animal}.",
 "The {trade} who made the carts in the {season} fitted the wheels to the road and the road, fitted, went easier under the carts than it had in years.",
 "The household stored the {food} in the loft in the {season} and the loft, stored, smelled of the harvest and of the work that had made it.",
]
def _append_extend(rng, out):
    if out.endswith('."'):
        return out[:-2] + ',"' + rng.choice(EXTEND)
    if out.endswith("."):
        return out[:-1] + "," + rng.choice(EXTEND)
    return out + rng.choice(EXTEND)
def maybe_extend(rng, out):
    if rng.random() < 0.62:
        out = _append_extend(rng, out)
        if rng.random() < 0.12:
            out = _append_extend(rng, out)
    return out
def filler_line(rng):
    t = rng.choice(FILL_TEMPLATES)
    def sub(k):
        if k == "people": return rng.choice(["villagers","neighbours","travellers","farmers","threshers","harvest hands","market folk","road menders","fair-goers","churchgoers"])
        if k == "place": return rng.choice(FILL_PLACE)
        if k == "item": return rng.choice(FILL_ITEM)
        if k == "animal": return rng.choice(ANIMALS)
        if k == "food": return rng.choice(FOODS)
        if k == "trade": return rng.choice(TRADES)
        if k == "season":
            v=rng.choice(SEASONS); return v[4:] if v.startswith("the ") else v
        if k == "tree": return rng.choice(TREES)
        if k == "river": return rng.choice(RIVERS)
        if k == "date": return f"the {rng.randint(1,28):02d}" if False else f"a day in {rng.choice(MONTHS)} in {year_words(rng.randint(1300,1899))}"
        raise KeyError(k)
    # simple placeholder replacement, avoiding re-scan issues
    out = t
    for k in ["people","place","item","animal","food","trade","season","tree","river","date"]:
        if "{" + k + "}" in out: out = out.replace("{" + k + "}", sub(k))
    if rng.random() < 0.62:
        out = out[:-1] + "," + rng.choice(EXTEND) if out.endswith(".") else out + rng.choice(EXTEND)
        if rng.random() < 0.12:
            out = out[:-1] + "," + rng.choice(EXTEND) if out.endswith(".") else out + rng.choice(EXTEND)
    return out

def contains_any(line, forms):
    return any(f in line for f in forms)
def make_sentence(rng, fn, value, forms):
    for _ in range(30):
        s = fn(rng, value)
        if not contains_any(s, forms): return s
    return fn(rng, value)

def main():
    rng = random.Random(SEED)
    # Build unique true pools, shuffled
    names = [f"{a} {b}" for a in TRUE_FIRST for b in TRUE_LAST]; rng.shuffle(names); names = names[:130]
    places = [a + b for a in TRUE_PLACE_A for b in TRUE_PLACE_B]; rng.shuffle(places); places = places[:130]
    items = [f"{a} {b}" for a in TRUE_ITEM_ADJ for b in TRUE_ITEM_NOUN]; rng.shuffle(items); items = items[:130]
    years = rng.sample(range(1412, 1900), 130)
    numbers = rng.sample(range(17, 985), 130)
    d_names = [f"{a} {b}" for a in DECOY_FIRST for b in DECOY_LAST]; rng.shuffle(d_names)
    d_places = [a + b for a in DECOY_PLACE_A for b in DECOY_PLACE_B]; rng.shuffle(d_places)
    d_items = [f"{a} {b}" for a in DECOY_ITEM_ADJ for b in DECOY_ITEM_NOUN]; rng.shuffle(d_items)
    assert len(set(names)) == len(set(places)) == len(set(items)) == 130
    # disjointness guard (substring safety)
    for pool in [FILL_PLACE, FILL_ITEM]:
        assert not any(any(p in t for t in names) for p in pool)
    rows = []
    for fi in range(1, 6):
        lines = []
        for ci in range(1, 27):
            idx = (fi - 1) * 26 + (ci - 1)
            tname, tplace, titem, tyear, tnum = names[idx], places[idx], items[idx], years[idx], numbers[idx]
            # avoid spelled number being a component word of the spelled year (e.g. seventeen inside seventeen hundred...)
            _all=set(numbers); _orig=tnum
            while num_words(tnum) in year_words(tyear) or year_words(tyear) in num_words(tnum) or (tnum in _all and tnum != _orig):
                tnum += 1
                if tnum >= 985: tnum = 17
            forms = [tname, tplace, titem, year_words(tyear), num_words(tnum)]
            n_lines = rng.randint(1920, 1945)
            # quartile placement for 5 true elements
            qs = [0, 1, 2, 3]
            elems = ["name", "place", "item", "year", "number"]; rng.shuffle(elems)
            assign = {}
            for qi, e in enumerate(elems[:4]): assign[e] = qs[qi]
            assign[elems[4]] = rng.choice(qs)
            lo = [130, 480, 965, 1450]; hi = [480, 965, 1450, n_lines - 20]
            pos = {}
            for e, qi in assign.items():
                for _ in range(200):
                    p = rng.randint(lo[qi], hi[qi] - 1)
                    if all(abs(p - q) >= 30 for q in pos.values()): pos[e] = p; break
                else: pos[e] = rng.randint(lo[qi], hi[qi] - 1)
            # 12 decoys
            decoys = []
            used = set(pos.values())
            for _ in range(12):
                for _try in range(200):
                    p = rng.randint(20, n_lines - 20)
                    if all(abs(p - q) >= 5 for q in used): break
                used.add(p)
                kind = rng.choice(["name", "place", "item", "year", "number"])
                if kind == "name": val = rng.choice(d_names)
                elif kind == "place": val = rng.choice(d_places)
                elif kind == "item": val = rng.choice(d_items)
                elif kind == "year": val = rng.randint(1300, 1899)
                else: val = rng.randint(2, 900)
                decoys.append((p, kind, val))
            gen = {"name": (s_name, tname), "place": (s_place, tplace), "item": (s_item, titem),
                   "year": (s_year, tyear), "number": (s_number, tnum)}
            # build chapter: index 0 = heading line
            chapter = [None] * n_lines
            depths = {}
            for e, p in pos.items():
                fn, val = gen[e]
                # forms excluding its own form for the self-check
                others = [f for f in forms if f != (val if e in ("name","place","item") else (year_words(val) if e=="year" else num_words(val)))]
                s = make_sentence(rng, fn, val, others)
                chapter[p] = maybe_extend(rng, s); depths[e] = p + 2  # 1-based line in chapter segment: heading=1, blank=2, chapter[1]=3, so chapter[p]=p+2
            for p, kind, val in decoys:
                fn = {"name": d_name, "place": d_place, "item": d_item, "year": d_year, "number": d_number}[kind]
                # resample value on retry: a fixed decoy number/year may embed the true number as a component word
                for _try in range(40):
                    s = fn(rng, val)
                    if not contains_any(s, forms): break
                    if kind == "name": val = rng.choice(d_names)
                    elif kind == "place": val = rng.choice(d_places)
                    elif kind == "item": val = rng.choice(d_items)
                    elif kind == "year": val = rng.randint(1300, 1899)
                    else: val = rng.randint(2, 900)
                chapter[p] = maybe_extend(rng, s)
            # incidental candidates: 60-70 lines per type, same template functions as true/decoy,
            # disjoint value pools, no true form present; indistinguishable in surface form
            inc_counts={}
            inc_fns={"name": s_name, "place": s_place, "item": s_item, "year": s_year, "number": s_number}
            for itype, fn in inc_fns.items():
                cnt=rng.randint(60,70); inc_counts[itype]=cnt
                for _ in range(cnt):
                    for _try in range(200):
                        ip=rng.randint(20, n_lines-20)
                        if all(abs(ip-q)>=3 for q in used): break
                    used.add(ip)
                    for _try in range(40):
                        if itype=="name": ival=rng.choice(INC_FIRST)+" "+rng.choice(INC_LAST)
                        elif itype=="place": ival=rng.choice(INC_PLACE_A)+rng.choice(INC_PLACE_B)
                        elif itype=="item": ival=rng.choice(INC_ITEM_ADJ)+" "+rng.choice(INC_ITEM_NOUN)
                        elif itype=="year": ival=rng.randint(1300,1899)
                        else: ival=rng.randint(2,900)
                        isent=fn(rng, ival)
                        if not contains_any(isent, forms): break
                    chapter[ip]=maybe_extend(rng, isent)
            # fill remaining with filler (guard against true-form collisions)
            for i in range(n_lines):
                if chapter[i] is None:
                    for _ in range(10):
                        s = filler_line(rng)
                        if not contains_any(s, forms): break
                    chapter[i] = s
            chapter[0] = f"CHAPTER {CHAPTER_WORDS[ci]}"
            # assemble into file lines: heading, blank, then content lines
            lines.append(chapter[0]); lines.append("")
            lines.extend(chapter[1:])
            rows.append({
                "global_chapter": idx + 1, "file": f"corpus_text_{fi}.txt", "chapter_in_file": ci,
                "name": tname, "place": tplace, "item": titem, "year": tyear, "number": tnum,
                "name_depth": depths["name"], "place_depth": depths["place"], "item_depth": depths["item"],
                "year_depth": depths["year"], "number_depth": depths["number"],
                "decoy_count": 12, "chapter_lines": n_lines, "inc_name": inc_counts["name"], "inc_place": inc_counts["place"], "inc_item": inc_counts["item"], "inc_year": inc_counts["year"], "inc_number": inc_counts["number"]})
        text = "\n".join(lines) + "\n"
        assert not any(ch.isdigit() for ch in text), "digit found"
        for bad in ["catalogued", "authoritative", "direct entry", "edition", "version", "benchmark", "test"]:
            assert bad not in text.lower(), f"banned {bad}"
        for out in OUTS:
            (out / f"corpus_text_{fi}.txt").write_text(text, encoding="utf-8", newline="\n")
        print(f"file {fi}: {len(lines)} lines, {len(text.encode())} bytes, sha256={hashlib.sha256(text.encode()).hexdigest()}")
    with open(JOB / "answer-key-holdout.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys())); w.writeheader(); w.writerows(rows)
    print(f"answer key: {len(rows)} rows, seed={SEED}")
if __name__ == "__main__":
    main()
