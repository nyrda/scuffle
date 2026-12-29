# Scuffle design

Scuffle installs, updates and launches the public World of Warcraft clients
without the Battle.net desktop client. It runs on Linux and is structured so
that a Windows build needs only a different runtime layer.

## Goals

- One installation folder holds every installed client and shares their content.
- A slim selector lists the public clients. Every client can be hidden, and each test or
  other public client can be shown on its own.
- Battle.net sign-in through the user's own browser, renewed automatically, for one
  account or several with quick switching.
- A download manager with a queue, pause and resume, a bandwidth limit, and
  cleanup of content no installed client needs.
- Updates are checked before launch and can run while Scuffle is open. With the
  user's consent they install by themselves, never while a game runs.

Not in scope: account ownership filtering, starting a client before its
download finished, and delta patches. The game
reports account problems itself after login.

### Client removal

The installed client's menu opens an in-app confirmation page. It quotes the
storage card's content size as an upper bound because other clients can share
those bytes. Keeping WTF, Interface and Screenshots is checked by default to
protect settings, addons and pictures. They move to
`Scuffle-backup-<code>-<uuid>` inside the managed root.

`Library.uninstall` runs under the library lock on the DownloadManager worker.
It refuses running clients, unfinished updates, and existing jobs, including
paused and failed jobs. It validates ownership against every other client's
installed and pending folder with case-insensitive comparisons. Removal checks
containment and refuses symlinks, junctions and anything mounted inside, such as
a bind mount, in game files, state, backups, and the CASC store. Linux bind mounts
of the same file system share its device number, so the mount table decides.

Before moving any files, it atomically writes `.scuffle/uninstall.json`. Readers
immediately treat that client as not installed. The game folder moves to
`.scuffle-trash-<uuid>`, selected settings move to the backup, and the client's
state folder moves into the trash too. Removal then rewrites `.build.info` and
removes the journal. Only renames come before that point, so the client is
either installed or removed. Each rename syncs both folders it changes. Deleting
the trash and the cleanup come after it and are best effort. A file that cannot
be deleted, such as one held open, stays in the trash and goes with the next
library operation. It never blocks other clients. An older trash is only deleted
while no journal exists, since an unfinished removal's trash can still hold the
settings.

A path that cannot be read, such as on a failing drive, never counts as absent
where that would lead to deleting or overwriting. The error stops the work.

The cleanup uses a zero compaction threshold. Other clients' plans keep shared
content alive. It waits while another client is running, or has any unfinished
download or update. Compaction gives a moved object its new location in one
commit and publishes the index before deleting a segment, so a crash keeps every
object. The store forgets the segment durably before its file goes. A file left
without its record is not taken on again, and the next cleanup deletes it. A
record without its file is dropped when no object is in it, which is what a
power loss left in earlier versions. When objects are in it, the store refuses
to open, since they are lost.

Every lock acquisition recovers an interrupted removal, and startup queues
recovery on the worker. Recovery is idempotent across each rename and deletion.
Once the trash exists, the game folder is in it, so a folder an addon manager
made in the old place since stays untouched. Before that, a game folder without
the client's own `.flavor.info` stops the removal, and the message asks the user
to move it away. Once started, removal cannot pause or cancel. Unstarted
uninstall jobs are ignored when restoring `downloads.json`, so a new launch
never deletes a client from an old, uncommitted confirmation.

### Moving the installation folder

**Move…** beside the folder in Settings moves the whole root to an empty or new
folder. It runs in `move.py` on the DownloadManager worker as a `MoveTask`,
which is not a job. While it is queued or running, `enqueue` refuses new jobs,
the client page disables its actions, `Launcher.play` refuses to start, and the
download bar shows the move.

The move refuses running clients, existing jobs, paused and failed ones too,
and a pending uninstall. The destination must be empty or missing, with an
existing parent. It must not lie inside the root, nor the root inside it. The
comparisons use `normcase` and `samefile` on existing ancestors, so another
spelling on a case-insensitive drive or a bind mount of the root counts as
inside. The root is walked under the library lock as uninstall walks it. Links,
junctions, special files and anything mounted inside refuse the move, and the
mount table decides for Linux bind mounts.

The journal is `move.json` in Scuffle's data folder, outside both roots,
because a rename carries the root's own `.scuffle` along. It records the
token, both paths, the mode, the phase and whether the move created the
destination. Each folder taking part carries `.scuffle/move.json` with the
token. `Library.locked()` refuses a folder with this marker and checks it under
the lock that the move holds while it writes the marker. After that the lock is
released, since Windows renames or deletes no folder while a file inside is
open. A lock file next to the journal keeps a second Scuffle from moving or
recovering at the same time.

- **One file system.** The source and the destination must both be ordinary
  folders, not mount points. One `os.rename` moves the root. The marker moves
  with it, so it shows which side the root is on after a crash. The setting is
  saved, the marker cleared and the journal dropped. A failed save renames the
  folder back.
- **Across file systems.** The rename fails with `EXDEV`, or
  `ERROR_NOT_SAME_DEVICE` on Windows, and the journal switches to copying. The
  free space must cover the root plus 1 GB. The destination gets its marker
  first, then every folder and file. Each file is synced, and `identity.json`
  goes last, so a partial copy is never taken for an installation. Locks and
  SQLite's `-shm` files are left out. The check compares the walk of both trees
  and every size. It compares every file outside `Data` and the published
  indexes whole, and both ends of the other files in `Data` over 4 MB. The
  copied store must then open and read back the newest object of each segment.
  Then the journal's phase becomes `switched` and the setting is saved. The
  phase becomes `deleting` and the source is deleted, its marker last. The
  copy's marker is cleared only after that, so no other process starts a job in
  it meanwhile. Cancel works until the switch. It raises inside the copy, and
  the rollback deletes what carries the token, except for the user's files.

Recovery reads the journal. A move that switched is finished: the setting is
saved, unless the user pointed it at a third folder since, and the source is
deleted. That needs the copy to still be an installation. While the phase is
`switched`, the copy also carries its marker. An installation without it was
made there after the crash. The source is whole in that phase, so the move is
undone if the copy is gone or was replaced. If only the new folder is an
installation, the move is finished instead. The same holds for a rename whose
marker is gone, since the start of another account can clear it. Once deleting
began and the new folder is gone, nothing more is deleted and the error is
shown.

A setting that fails to save keeps its old value in memory too, so no later
step takes the new folder as saved and deletes the source. Any other move is
undone: the setting is saved again if the file already names the new folder,
the partial copy is deleted, its own folder too when the move created it, and
the source's marker is cleared. Recovery deletes only a folder that carries the
journal's token, so a folder the user put there after a crash stays. It also
removes the debris of a marker write that a crash cut short. A source with a
running game, or with something that fails to delete, stays with its marker and
journal for the next start.

The user, a game or an addon manager can use either folder while a copy runs
and after a crash. So one rule decides in both folders what a deletion may
take. A file goes only if the folder that stays holds its content, or if it
still holds what this running move copied. For that the move remembers a hash
of what it wrote to each file. An original stays all the same when its copy is
gone by then. Times decide nothing, neither which of two files is newer nor
whether one changed. A restored backup, an unpacked archive or another clock
makes the first answer wrong, and Windows and FAT drives keep no time of a
change that a program cannot set back. A folder goes when it is empty and the
folder that stays has it too, or when the running move made it.

After a crash that memory is gone and the two folders are compared. A file of
the source must equal the one in the new folder. In an unfinished copy the
beginning of the original is enough, since a crash cuts a file short. So a
failed move can be tried again at once, while after a crash a copy whose
original changed stays. An old version in the source stays too when the new
folder changed since, because nothing tells it from a file of the user.

`Data` is too large to compare. The source's `Data` goes whole, since the game
writes there and the user does not, but only while the new folder has game data
of its own and not a link to the old. When a running move is undone, the copy's
`Data` goes where size and times are still those of the copy. After a crash it
goes where the source has that name. A file that the folder that stays has only
as a link never goes, since the link can lead to it.

Each file is checked right before it goes, at last whether it changed since it
was compared, and folders go from the deepest up.
What arrives meanwhile stays. The deletion also looks again, for each folder
and file and before Scuffle's own state goes, whether the folder that stays is
still the same installation, which carries the marker of the move while this
Scuffle runs, and whether a link or a mount now leads out of the folder being
deleted. If not, or if one does, it stops and keeps the journal. Whatever fails
after the switch, such as a file or a marker that a virus scanner holds open,
waits for the next start in the same way, and the move counts as done.

Whatever stays for good keeps its place, and the window names the folder. If
it is the destination, the window also says that a new move needs it empty or
another one. If both paths lead to one folder by then, through a link or a
mount, that is the only copy and nothing is deleted. Nothing is deleted
through a link at the folder's own place either, such as one to where the user
moved it. A folder that holds the other one is not deleted and waits for a
later start.

A move is undone only while the source is there. If neither folder holds the
whole installation, a drive is away, perhaps with its empty mount point left.
The journal then waits, because the marker on that drive locks the
installation. Once the setting names an installation without this move's
marker, nothing waits any more. That is a third folder, or one the user made
again at one of the two places. The journal and the markers go, and what is
left of the two folders stays.

A marker without a journal is cleared at the start when the setting names its
folder. Earlier versions left one when a drive was away, and the user can have
deleted a damaged journal. The move of another account looks similar from here,
since its journal is in that account's data folder. A marker therefore names
its journal, and one that names this account's own is cleared. A marker of an
earlier version names none. It stays while the other folder it names carries
the same token or may not be read, since a marker is private to the account
that wrote it. The source is marked again once the destination is, in case such a start
cleared it in between. A missing folder does not keep the marker, since an
installation left locked would then stay so.

The window settles the setting and the markers before it opens the library,
which takes no time. The worker then deletes the other folder as a settling
`MoveTask`, so a large deletion never holds up the window. The command line
recovers in full before it opens the library. Within a running Scuffle, a
move that fails or is cancelled at any point runs the same recovery at once, from the journal on
disk rather than from its own copy, which a failed write can leave ahead. A
test kills a real process at every rename, write, copy and deletion of both
modes and checks that one complete root remains and that recovery ends at it.

Nothing inside the root names its own location. Client states, plans,
`.build.info` and the store's catalogue use paths relative to the root.
`downloads.json` names the root, but a move needs an empty queue. The new
manager writes the new root with its next save. The shared Wine prefix stays in
the data folder and maps `Z:` to `/`, so the game reaches any root. The game
writes `InstallPath` under `HKLM\Software\Wow6432Node\Blizzard Entertainment\World of Warcraft`
and Windows Error Reporting entries itself, with the folder it starts from. It
rewrites them on its next start, and Scuffle reads neither, so the move leaves
the prefix and the Windows registry alone.

## Clients

The client list is built from Blizzard's own data when Scuffle runs. Three
sources feed it.

- **Battle.net's public catalog**, the `catalogs` product on the CDN, says which
  World of Warcraft installs Battle.net offers. `battlenet.py` reads it.
- **The version service** gives each product's build for the chosen region, and
  discovery checks that a product downloads without a key. `discovery.py` does
  both, see Discovery.
- **The product configuration** of each client gives its folder name
  (`shared_container_default_subfolder`) and extra launch arguments at install
  time.

### The Battle.net catalog

The `catalogs` product's versions table has a row per catalog format, such as
PUB-30, instead of a row per region. Each row's build configuration names a root
file, and every file is plain JSON whose MD5 is its key, not BLTE. The root lists
fragments. The `world_of_warcraft` fragment without a `requires` condition has

- an `installs` table that maps each install UID to its NGDP product, such as
  `wow_ptr` to `wowt` and `wow_classic_anniversary` to `wow_anniversary`, and
- the `WoW` product's `types`, one per install UID, with a name, a category such
  as live or in development, a `deprecated` flag, the Battle.net product it shows
  under (`WoWC` for Classic, `WoWF` for Forever) and game packages. Classic Era's
  packages carry the `-initialgamemode=cera`, `chc` and `csod` arguments.

Scuffle reads the newest format first and falls back to an older one when the
newer one cannot be read. The result is a table keyed by product code with the
install UID, the name, a kind and the game modes. The kind is live when the
type's category is a live one and it is not deprecated, test when its type, UID
or code names a PTR or a beta, and other otherwise. A table in which World of
Warcraft itself is not a live game is rejected, as it is when the types cannot
be read.

The table is cached as `catalog/battlenet.json` in the cache folder and read
again with the version service once it is six hours old. A catalog that cannot
be read or is rejected leaves the cached table in place. `catalog_snapshot.py`
holds the table as `tools/catalog_snapshot.py` read it, so a first start without
a network lists the clients. Scuffle uses whichever of the cache and the
snapshot is newer. The cache also keeps what earlier catalogs said about
products the current one no longer lists, so an installed client keeps its
install UID and name.

### What Scuffle adds

`catalog.py` keeps what Blizzard's data does not hold, for the games Scuffle
knows: the family the selector groups by, a short description, the preferred
order, whether a build that is not live is a test or an other client, the mode
ids settings and shortcuts store, and Classic Era's modes for the Era PTR, which
the catalog lists without them.

The preferred order puts Forever first, as the game most people play, then
Retail and the Classic clients. Forever's family leads the selector, and a first
start opens on Forever.

Known clients keep Scuffle's names. Battle.net's are no clearer for them, and
several would go out of date: Classic Era is "World of Warcraft Classic", which
does not tell it from the other Classic clients, the PTRs are named after the
patch they test, such as "Midnight 12.1.7 PTR", and Forever is "WoW: Forever",
whose prefix every client in Scuffle shares. The Forever PTR keeps the product
code and the `_classic_beta_` folder of the beta it replaced, and Battle.net
names it "PTR (WoW: Forever)". A product Scuffle does not know
takes Battle.net's name without that prefix, its family from the Battle.net
product it shows under, or from its version as `lineage()` reads it, and its
family's glyph.

| Field | Comes from |
| --- | --- |
| Product code | the catalog's `installs` and the version service |
| Install UID (`-uid`) | the catalog, then an earlier catalog or the snapshot for a product it dropped, then the code |
| Live, test or other | live from the catalog, test or other from Scuffle's table, then the catalog |
| Name | Scuffle's table, then the catalog, then the version line, version and code |
| Family | Scuffle's table, then the catalog's product, then the version |
| Modes | the catalog, with Scuffle's mode ids and short names, then Scuffle's table |
| Version | the version service |
| Folder name | the product configuration |
| Glyph, colour, description, order | Scuffle's table, then the family |

### What is listed

| Category | Listed |
| --- | --- |
| Live | unless hidden |
| Test, the PTRs and betas | when chosen or installed |
| Other | when shown, and chosen or installed |

A live or test client Scuffle knows is offered while the catalog or the version
service names it, and needs no check that it is public. Every other product is
offered once discovery finds it public, as the category the catalog gives it. So
a game Battle.net starts to offer as live, under a product code Scuffle has never
seen, is listed as a live client after one check, with no change to Scuffle. A
live game the catalog no longer offers, because it is deprecated or gone, becomes
an other client. When two listed clients would share a name, the live one keeps
it and the other takes Battle.net's name or adds its code, such as
`Forever (wow_forever)`. A test or other client whose live client is gone belongs
with the first live client of its family.

An installed or downloading client stays listed whatever the catalog says, and
keeps the install UID and name it had. Settings, launch options, shortcuts, Steam
entries and game accounts are keyed by product code, so they follow a client
through these changes.

Each client's `.flavor.info` holds the NGDP product code. Every client launches
its own executable, such as `Wow.exe`, `WowT.exe` or `WowB.exe`, with
`-launcherlogin -uid <install UID>`, plus its mode's arguments.

### Look

Scuffle ships no Blizzard artwork, logos or icons. Each client's tile is drawn
in code: a gradient in the client's color with a plain glyph. Retail has a star,
Mists of Pandaria Classic a crescent, Burning Crusade Anniversary a flame,
Classic Era an hourglass and Forever a loop. Test and other public clients take
their live client's glyph, with stripes for a test client and dots for an other
one. A live client Scuffle does not know takes its family's glyph and color. The
client page tints its header band with the client's color and draws the glyph
large and faint at its top right. The main button and the progress bar take the
client's color, darkened until white text on it reaches 4.5:1. Pause and the
other secondary states keep the neutral button.

The app icon is samekh, the Phoenician letter whose name most likely means a
prop or a support, in tan on the dark tile. It is a stake with three
crossbars, which keeps a hint of a club without drawing a weapon.
`ui/icon.svg`, for 32 px and up, tilts it a few degrees and tapers its strokes,
as if cut by hand. `ui/icon-small.svg` stands it upright with heavier, square
strokes on the 16 px pixel grid, so it stays sharp at 16 to 24 px. The tray icon always uses it, the
Nix package installs it in the 16, 22 and 24 px icon folders, and the Windows
`.ico` takes its small sizes from it.

### Discovery

`discovery` reads the version service's summary at
`us.version.battle.net/v2/summary` and the versions table of every World of
Warcraft product for the chosen region. The selector shows each client's
published version and marks a test or other build whose patch is behind its
live client as older than live, or as an old build.

A product that is not a live or test client Scuffle knows is offered only when it
is public. Scuffle
reads it as an install would: the product configuration, the build
configuration and the install manifest must download and decode without a
decryption key, and the manifest must hold a game executable. The vendor,
development and NEV products (`wowv*`, `wowdev*`, `wownev*`) and
`wowlivetest2` fail this check. `wow_cn_beta` passes it but supports only
Simplified Chinese, so it is offered only when the language is Chinese.
`wow_classic_titan` publishes only a Chinese build, so it is not listed in the
other regions. A public product the Battle.net catalog does not name gets a label
from its version line, version and code, such as `Classic 3.4.1 (wowq)`, and
launches with its code as the install UID.

A failed check is kept as a verdict only when it would fail again, such as a
configuration that needs a key. A timeout, a connection error or a server error
gives no verdict. The product is checked again on the next refresh, and one that
was public before stays offered until then. Each client must install into a
folder of its own, so an install whose published folder another client already
uses is refused.

The result is cached per region in the cache folder for six hours. The window
starts with the cached list and the last good Battle.net catalog, or with the
snapshot's clients when there is none, and refreshes both on a worker thread. A
product whose build did not change is not checked again.

## Installation folder

Scuffle owns its folder exclusively. Battle.net must not manage it.

```text
<root>/
  .build.info           one row per installed client
  Data/config/          build, CDN and keyring configurations
  Data/data/            shared CASC segments and indexes
  Data/indices/         CDN archive indexes
  _retail_/ _forever_/  per-client executables, settings, logs and add-ons
  .scuffle/            inventory, per-client plans and state, staging
```

Content is addressed by encoding key. A key needed by several clients is
stored once. Cleanup removes keys no installed client references and compacts
the affected segments.

### Damaged records

A power loss, a full disk or a failing one can leave a record in `.scuffle` cut
short or as something else. `library.py` decides that in one place, where it
reads the record: `state.json` and `uninstall.json` have to hold everything that
is read from them, in the right types, and a client's `state.json` has to name
that client. The check is no stricter than what an install writes, so an empty
column in a row Blizzard publishes damages nothing. Everything else sees a usable
record or none. A file that cannot be read is no damaged one, and its error stops
the work. An update builds `.build.info` before it replaces the first file, so
nothing it reads of other clients can stop it halfway.

A client whose `state.json` is damaged is neither installed nor absent.
`Library.state` has nothing for it and `installed` leaves it out. `damaged` lists
it, and `damage` names the client and the file.

- Other clients play and update as before. Their updates carry on, since
  refusing them would let one damaged file hold every client back. The damaged
  client keeps the row it has in `.build.info`. Cleanup refuses until the client
  is repaired, so none of its content goes.
- The window lists it as Damaged and offers **Repair**. That installs the
  published build over the files that are there. There is no installed build to
  verify, so the repair reads every stored object of the published build and
  downloads only what is missing or damaged. Settings and addons stay. The region and language come
  from its row in `.build.info`, or from the settings without one. Verify and
  update fail with the reason, since only a repair or an install writes the
  record again.
- A client Blizzard no longer offers cannot be repaired, and an uninstall needs
  the record. The message therefore also says how to let go of the client by
  hand: delete its folder below `.scuffle/clients`. Its row then goes with the
  next change, its content with the next cleanup, and its game folder stays.
- Without the record, its game is any that runs from a folder with the client's
  `.flavor.info`, or from one whose mark cannot tell and that no other record
  names. The window shows such a game and can close it, and automatic updates
  wait for it, since it uses the same store. A repair also looks in the folder
  it installs into. The installation folder does not move before the repair. No
  other product is installed into a folder with the client's `.flavor.info`.

A damaged `uninstall.json` names no client that could be trusted, and files may
be half moved. No client is hidden then, and `Library.locked` refuses, so
nothing in the folder is deleted, written or updated, apart from the helper
files SQLite makes when a database is read. The queue opens without starting a
job by itself. The window says on every client's page where the file is and what
to do by hand: move the trash away first, since it can hold the settings and the
next operation without a record deletes it, then delete the file. The client can
then be uninstalled or repaired like any other. Starting a game stays possible,
since that takes no lock.

A damaged `pending.json`, also one without a phase Scuffle writes, counts as an
update that has begun to replace files. The client is not playable until an update
has finished, however often one is paused before that.

### Storing objects

A client has about a million objects of about 80 KB, so per-object costs set
the speed of downloads and seeding, especially on Windows, where opening a file
and committing to SQLite cost more.

- Each object is verified, appended to the newest segment and recorded under a
  SQLite savepoint, so a failed object rolls back alone and its bytes are cut.
- The segment taking appends stays open between objects.
- Records commit every 256 objects or every second. A checkpoint every few
  hundred objects syncs the segments and marks them durable.
- After a crash, recovery checks the segment tails past the last checkpoint and
  records every complete span an unfinished batch left there. A batch appended
  after bytes the game wrote into a segment cannot be found that way. It is lost
  and fetched again.
- A seed object is read once and checked in memory, from a segment file that
  stays open, since seeding reads in physical order.
- The game compacts segments with free space, such as the space a cleanup leaves
  below its threshold. It moves the live spans together, writes each header
  over the nine-byte key it indexes by, writes new indexes and shortens the
  file. The store remembers the index files it published. When the latest ones
  differ, it reads them and takes on every new place where the object's header
  and BLTE check out. A shortened segment counts as whole again only when all
  its objects end inside it. Anything else still fails as a loss.
- An update publishes its objects only when it ends, so a game that compacts the
  newest segment meanwhile knows only the published ones and shortens the file
  over the rest. Retail did that to a Forever update on Windows and cut 190 MB
  of its objects off. Objects that were never published and end past the
  shorter file are therefore forgotten, and the update fetches them again. Only
  when a published object is cut off too does the store keep refusing.

### Checking files

A check compares the installed build with its plan: every object, every
installed file, the build configurations and the published indexes.

- An update plans the new build into `plan.sqlite` before it downloads. While it
  is unfinished, the check plans the installed build into
  `installed-plan.sqlite` from local content and uses that. Activation deletes
  it.
- Publishing records the end of the newest segment. Objects appended after it,
  such as an unfinished update's, are not in the published indexes yet, or are
  still published at an older location. The index check accepts that for them
  only.

### CDN requests

Every region row names its CDN hosts. For EU every WoW product currently names
only `level3.blizzard.com`, so failing over to another host is often not
possible. A CDN edge that has not cached a range first fetches it from its
origin, which can take several seconds. Content less popular than Retail's,
such as Forever's, often takes this path.

- A request waits up to 30 seconds for its first byte.
- Once the body flows, 5 seconds of silence, or less than 1 KB/s, count as a
  stall. The request then fails over to the next host or retries.
- Every object is verified against its key, so any advertised host is safe.

### Archive indexes

A download looks up which CDN archive holds each object. Blizzard often does
not publish a build's archive-group index, and Forever's builds list about 1400
archives. Scuffle then fetches every archive's own index, about 7 million
locations in all.

- Blizzard's hosts take seconds to refuse a missing group index, with 403 or
  404. Each host is asked once, and none when every archive's own index is
  already in the lookup table.
- Indexes download in parallel and are verified before they are cached.
- One thread appends each index's rows to a staging file, committed with its
  tag, so an interrupted import resumes.
- Once all are staged, the rows are sorted into the lookup table in one
  transaction and the staging file is deleted. Inserting them index by index
  rewrote most of the table every time. That took minutes and grew the SQLite
  log to 20 GB.
- The client shows how many indexes are done.

### Importing an installation

An import is an install job with a seed source. `downloads.json` keeps the
source's path and the choice to copy settings, so a paused or restored import
seeds again from the same folder. Trying a failed import again keeps both.
When `.build.info` records a known region in its `Branch` column (preferring
an active row), the import shows and uses that region before falling back to
the region in settings. Before the job takes the library lock it checks that the source still has
`.build.info`, `Data` and CASC indexes. A source on a disconnected drive fails
the job with that reason before anything is read or planned. A source that
disappears while it is read makes the seed skip the missing objects, and the
CDN supplies them, as it does an archive-group index that is damaged in the
source. Every stored object is verified either way. An object the installation
folder cannot take, such as on a full disk, ends the import at once.

The source is only ever read. The seed opens it read-only and keeps its index
cache in the library's state folder. Enqueueing refuses a source that contains
or lies inside the installation folder by name, since it runs on the window's
thread. Before the job creates the installation folder, it compares the
folders themselves, through links and by device and inode, because a
case-insensitive mount names one folder `WoW` and `wow`. Uninstalling, cleanup
and every other library operation stay inside the installation folder, so they
never reach it. The window touches the source only through workers, so a
stalled drive never freezes it.

`imports.Search` runs on a worker thread and yields installations as it finds
them. It checks each place to a fixed depth, never follows a symbolic link or
junction, visits each folder once by device and inode, reads at most a few
thousand entries per folder and stops after 12 seconds or 20,000 folders. On
Linux it skips places, folders and recorded paths on network file systems
listed in `/proc/self/mounts`. On Windows only local fixed drives are searched,
recorded paths included. A folder that hangs in the kernel cannot be
interrupted, so the page stops waiting a few seconds after the search's
deadline and the worker is left to finish on its own. The places are `~/.wine`,
`~/Games`, Bottles and Flatpak Bottles, every Steam `compatdata/*/pfx` of every
Steam library, and `/mnt`, `/media` and `/run/media/<user>`. They are listed on
the worker when the search starts, inside its time budget. A folder holding
`drive_c` is searched as a Wine prefix. On Windows they are Program Files and
every local fixed drive. Battle.net's `ProgramData/Battle.net/Agent/product.db`
is a protobuf file whose strings include each installation's path. Every string
that looks like a Windows path is checked, which needs no knowledge of its
field numbers. Inside a prefix, `C:` maps to `drive_c` and other drives to the
prefix's `dosdevices` links.

A folder is an installation when it has `.build.info` and a `Data` folder with
CASC indexes and is not a Scuffle folder. Its clients are its subfolders whose
`.flavor.info` names a product, or whose name Battle.net uses, such as
`_classic_era_`. A subfolder counts only when `.build.info` lists its product
or it holds a game executable, since Battle.net leaves a removed client's
folder behind with its settings.

Copying settings runs after a successful install under the library lock. It
walks the source client's `WTF` and `Interface` folders without following
links, copies regular files only and reuses a target folder of the same name in
any case, such as the `INTERFACE` an install creates. An existing file is kept
unless it is still byte for byte the `Config.wtf` the install wrote. Each file
is written through a temporary file, synced and renamed, so neither a crash nor
a power loss leaves a partial file that a later run would keep. The game or an
addon manager can write there meanwhile. So a new file never replaces one that
took its name since, and the `Config.wtf` is compared again once its copy is
ready. Nothing is written into a target folder that cannot be listed, since what
is in it may be the user's. The client page then says so. Several files
are copied at a time, since most of the time goes into waiting for the drive.
The folders are synced last. The client shows how many files are done. A pause
or closing Scuffle stops the copy between files. The import then stays in the
queue, and resuming it copies the rest. Files that already have the source's
content count as copied, so the final count covers the earlier runs. Verify is
not offered meanwhile, since a job of another kind would replace the import. A
target folder that is a link is skipped. A failed copy is reported on the client
page and leaves the install complete.

Adopting a wowupdater installation stays on the command line. It renames the
source into the installation folder, which conflicts with leaving an imported
installation untouched.

## Components

| Module | Responsibility |
| --- | --- |
| `ngdp` | version and CDN discovery, manifests, BLTE, CASC store |
| `library` | the installation folder, its clients, plans, activation, verification and cleanup |
| `downloads` | the queue, pause and resume, bandwidth limit and progress events |
| `imports` | finding installations to import, their clients, copying their settings |
| `auth` | browser sign-in, renewable session, game ticket issue |
| `runtime` | Wine or native Windows, the bridge, Proton discovery, game processes |
| `ui` | the PySide6 interface |
| `cli` | the same operations for scripts and tests |
| `diagnostics` | the plain-text report for bug reports, without private data |
| `instance` | one window per user, and handing later starts to it |
| `shortcuts`, `steam` | app launcher entries, Start menu links and Steam's non-Steam games |

The interface only calls the library, downloads, auth and runtime APIs. All
long operations report progress as events. Downloads and sign-in can be
cancelled. The update check and ticket exchange before a launch take seconds
and run to completion.

### The interface

`ui/app.py` holds `MainWindow`. It owns the state that every page reads, such
as the launch phases and the messages, and its `refresh` turns that state into
what the list, the pages and the download bar show.

A feature with state of its own is a part beside the window. A part is a
`Part` from `ui/bus.py`. It holds the window and reaches everything else
through it.

| Part | Holds |
| --- | --- |
| `accounts` | the account controls in the sidebar and a sign-in under way |
| `games` | which games run, whoever started them, and the ones asked to close |
| `updates` | which clients are behind, and the check that finds out |
| `catalog_refresh` | what the last check of the client catalog said |
| `import_flow` | the search for installations to import |
| `move_flow` | the offer and the outcome of moving the installation folder |
| `self_update` | the newer Scuffle release and how far its update is |
| `start_requests` | the starts a shortcut asked for and the ones waiting for a game |
| `navigation` | the keyboard actions on controls in the page’s focus chain |
| `gamepad` | the controllers and which controls are already held |
| `background` | the tray icon and whether the window is hidden in it |

A part that starts worker threads has signals of its own for their results.
The window's own workers answer through `Bus`.

On first use the client page offers **Choose folder…** and **Import…** even
when a notice is showing. Both use the normal destination picker. Confirming
the folder returns to the selected client for **Install**, or continues to
the source picker for an import. Changing libraries clears failures belonging
to the old queue.

While the window has focus, gamepads send key events to the focused control
or its open menu. Linux reads the joystick device's axis and button maps.
Windows compares XInput snapshots. Both ignore controls held when the
window gains focus. Arrow keys move between buttons in Tab order, except
where a group uses them to select an option. Text fields, trees and lists
keep their native editing and selection keys.

`ui/pages/` has one module for each page, and `pages/base.py` holds what they
share. A page shows what the window gives it and says through signals what the
user asked for. The settings page also saves the settings itself.

## Updating Scuffle

`selfupdate.py` reads GitHub's latest release once a day, without an account.
Drafts, pre-releases and anything not newer are ignored. Only addresses under this
repository's release downloads are used. The update only happens when the user
asks, because the program it replaces holds the Battle.net session.

1. The file is downloaded beside the program and must match the release's size
   and its line in `SHA256SUMS`. The AppImage is downloaded as `.new`. The Windows
   package is a zip, `Scuffle.new.zip`, of `Scuffle.exe` and the folder of its
   version, `scuffle-<version>`. The folder is unpacked beside the running
   version's own folder, as `.partial` until it is complete, and the program as
   `Scuffle.new.exe`. An entry outside those two refuses the release.
2. It must run with `--version` and name the release's version. So a package that
   cannot start here, or a wrong file under the right name, changes nothing.
3. The running program is replaced. Linux hard links it as `.old` and renames the
   new file over it, which is atomic. Windows cannot overwrite a running program,
   only rename it, so it renames the program to `.old` and the new file to its name,
   and renames back if the second step fails. A power cut between those two renames
   is the one moment the program has no file of its name, and `Scuffle.old.exe`
   still beside it is the working copy.
4. Scuffle restarts once it has released the window's lock, or a new start would
   hand its request to the window that is closing. The new version removes `.old`
   once its window is up, and in the Windows package the other `scuffle-<version>`
   folders. A failed or interrupted update leaves only names like these, so the
   next start of either version clears them.

The Windows package is a folder because a one-file program unpacks itself on
every start, which took about 9 seconds with the sign-in window's browser
engine inside. Each version's folder has its own name, since Windows cannot
rename or replace a folder whose program and libraries are running. Only the
program is swapped, as before.

A new Scuffle is started without the AppImage's own variables, and with
`PYINSTALLER_RESET_ENVIRONMENT`, which keeps PyInstaller's variables of the
running Scuffle from reaching it. The restart waits while a game runs or a download is
active, and repeats that check after the download, since a game can start during
it.

A checksum from the same release catches a damaged download, and does not protect
against someone publishing a release in this repository. Scuffle does not verify
GitHub's build attestations. They are there for people who want to check a download.

## Logs

`events.py` writes `scuffle.log` in the logs folder, rotated at 1 MB with three old
files: launches with their arguments, the names of their variables and their
wrappers, how each run ended, close requests, downloads, Scuffle updates and the
sign-in's progress. It takes names, versions, codes and times, never a ticket, a
token or an email.

Each run of a game on Linux writes its output to `logs/games/<client>-<time>.log`,
and the ten newest runs of each client are kept. The file is the child's own, so
it outlives a Scuffle that quits while the game runs. Scuffle's quiet default of
`WINEDEBUG=-all` becomes `-all,err+all` there, so Wine's errors and an unhandled
exception reach the log without the noise. A variable of the user's wins.

The launcher's exit code says little about the game. umu-run runs it in a
container, and GameMode's library aborts the container's `bwrap` at exit, so even
a game that quit on its own ends its launcher with a signal. The bridge therefore
waits for the game and writes its exit code as the run log's last line, and that
code decides whether the game crashed. Windows starts the game itself and has its
code directly.

## Memory

The window alone uses about 130 MB, of which 65 MB is shared libraries. A download
adds what its network threads hold, at most `workers` groups of 8 MB. With
glibc's defaults it added far more, and kept it. Network threads allocate those
buffers and another thread frees them, so each thread's arena fills with free
space the system still counts: a download alone reached 300 to 400 MB, and stayed
near 300 MB afterwards with 5 MB in use. `memory.py` therefore sends buffers from
1 MB up to `mmap`, which returns them when freed, limits the process to two arenas
and trims after each job. The window with a running download now uses 240 to
290 MB, at the same speed, and about 140 MB once the job ends.

The sign-in window's browser engine is loaded the first time a run needs
Battle.net's page. It adds about 150 MB, counted with its two helper processes
and shared pages once, and keeps them until Scuffle quits, since the engine
cannot be unloaded. Signing in again with the kept browser session is one plain
request and loads no engine. That is the sign-in of most days, so most runs
never load it.

Holding Shift turns **Close game** into **Force quit**. The window asks for the
key's state a few times a second while it shows. A filter on every event of the
application would be the direct way, but it also sees the engine's own objects,
which Python cannot hold, and that ends the process.

## Sign-in

1. A logon without a ticket returns Battle.net's sign-in URL.
2. Scuffle shows that page in its sign-in window, or opens it in the user's
   browser when they chose that.
3. After signing in, the page is sent to `http://localhost:0/?ST=...`, which
   nothing can open. The sign-in window reads that address itself. From their
   own browser the user copies it, and Scuffle reads it from the clipboard when
   its window regains focus, or the user pastes it.
4. `VerifyAuthToken` completes the logon, and `GenerateAuthToken` reserves the
   first renewable ticket.

Each launch consumes the saved ticket, reserves its successor and issues a
separate game ticket. Those tickets expire: every one that sat 8.3 hours or
more was rejected, and the longest that still worked sat 3.4 hours. So a session
alone asked for a new sign-in about once a day.

### Staying signed in

What lasts is not a ticket but the browser's session with Battle.net's site. A
browser that is still signed in is sent on to the address with a new ticket at
once, with no form and no second factor. The user's own browser did that for at
least eight days. The sign-in window gives Scuffle such a session of its own,
as the Battle.net app has one in its embedded browser.

- **The window.** `ui/websignin.py` shows Battle.net's page in Qt's browser
  engine, on the sign-in page of the window, under a line with the site's
  address. Scuffle reads two things from it: the address the page is sent to
  after the sign-in, and the cookies Battle.net sets. It runs no script in the
  page and never reads the page or what is typed.
- **The session.** The engine's profile is in memory only, so it writes
  nothing to disk. The cookies of Battle.net's own domains go back with the
  ticket and are kept in `web-session.dpapi` beside the login's session,
  protected with DPAPI like a ticket. The bridge protects values up to 32 KiB
  for that. Session cookies are kept too, as a browser that is never closed
  keeps them.
  The answer that redirects can renew a cookie, and the engine may report that
  only after the redirect. It reports cookies in the order they were set, so
  Scuffle then sets one of its own, for a name that cannot exist. Once that is
  reported, the session is whole. If it never is, the sign-in ends after five
  seconds with what is there.
- **Signing in again.** When Battle.net rejects a login's saved tickets, the
  launch signs in again with the login's cookies. `auth/websession.py` first
  asks for the sign-in address itself, with those cookies and without a
  browser. The login's folder stays until the new sign-in is saved. A sign-in
  that is cancelled or loses its connection then costs neither the cookies nor
  the account's place in the list, and the next Play tries again. Battle.net answers a session it knows with a redirect straight to
  the address that holds the ticket, before any page, so the launch goes on and
  nobody was asked. Only the answer's status, the address it points to and the
  cookies it sets are read. A redirect is followed only to Battle.net's own
  domains and never away from HTTPS, for at most five requests. The request
  names a browser as its sender, since the session is a browser's. Whether
  Battle.net would answer a request under Scuffle's own name was not tried.
- **When that takes the page.** A page in answer is for the user. Then, and
  when Battle.net does not answer, points elsewhere or the logon rejects the
  ticket, the same cookies go to the sign-in window. The page is loaded with
  them and is not shown. When it is sent on to the address, the launch goes on
  as above. When it stays, after a moment to settle, or does not load, the
  window shows it and the user signs in.
- **One form for both.** The plain request keeps the session as the window's
  browser writes it, one cookie to a line, with the cookies the answer set and
  without those it took back or that ran out. So either reads what the other
  kept, and the cookies of either end are kept for the next time. A session
  from the window also signs in again this way after the user chose their own
  browser, and in a package without the engine.
- **The sandbox.** Chromium shuts each page's process into Linux namespaces,
  and stops the whole process when it cannot. Before the engine starts, a
  child Python tries to make a user namespace and in it PID and network
  namespaces. Where that fails, as for a program without an AppArmor profile
  on Ubuntu 24.04 or for root, the engine runs with `--no-sandbox`, and the
  page runs with Scuffle's own rights. It only shows Battle.net's sign-in.
- **Accounts.** Each login has its own cookies. **Add account…** and a sign-in
  with none kept start from an empty browser, so no account is signed in to by
  itself.
- **The user's browser.** **Use my browser instead** is the sign-in as it was,
  for a password manager or a security key the engine has no access to. The
  choice is the setting `sign_in_with_browser`. Such a sign-in has no cookies
  to keep, and a package without the engine always uses it.
- **What was tried first.** The logon record's `login_ticket` is only the
  presented ticket again, and it does not outlast the session. Signing in as
  the Battle.net app, with title `App`, and presenting that sign-in's ticket
  again 8 hours later was rejected, and the app's page ignores a browser that
  is already signed in. `login-ticket.dpapi` is from that time and nothing
  writes it.
- **What is not known.** How long Battle.net keeps a session of the sign-in
  window, and whether it treats the engine like the user's browser.
  `history.jsonl` records for each sign-in whether it was in the sign-in
  window, with the kept browser session, with that session without a browser,
  or in the browser.

A rejected session with no browser session left starts the sign-in again.
Battle.net can also refuse every logon from one build, with status 33
(`ERROR_SERVER_IS_PRIVATE`), as it did for a while after publishing
Forever 1.60.1.70790, before accepting that build again with no change on our
side. That says nothing about the session, so Scuffle keeps it, opens no browser
and asks the user to try later. It always logs on as the build it starts, as the
game does, and never sends another build's number to get past the refusal. The
Battle.net app itself logs on as `App` with its own version and only then asks
for a `WoW` token.

Battle.net can hold a logon in a login queue, as it did when Forever opened. The
listener then sends `OnLogonQueueUpdate` about every 25 seconds, with the place
in the queue and an estimated exit as Unix time, and `OnLogonQueueEnd` now and
then, followed by more updates. Only the logon's own result ends the wait. It
also closes a queued connection after a minute or two. Scuffle then logs on again
over a new connection, for up to 30 minutes, and shows the place and the estimate
as the launch phase. The game
reads its ticket only from `HKCU\Software\Blizzard Entertainment\Battle.net\Launch Options\WoW`,
so Scuffle writes `WEB_TOKEN` and `ACCOUNT_TS` there right before launch.
Scuffle never reads or uses Battle.net's own saved login.

The game reads the key as it logs on, several seconds after its process starts,
and leaves the values in place. Every game reads the same key, so a launch
keeps the session lock until its game is done with it. Otherwise a second
launch replaces the ticket and WoW account before the first game reads them.
Two Retail games started 7 seconds apart both logged on as the second's
account, and the second then failed with WOW51900308.

- The game logs on over its own connection to Battle.net's port 1119, with
  the ticket it read. It closes that connection once it is logged in to its
  WoW account and has joined the realm, or when the logon failed. A Retail
  start opened it 13 seconds after the process started and closed it 11
  seconds later, at the character list. From a hard disk on Windows it
  closed 41 to 45 seconds after the start.
- So the lock goes once a game process that was not running before the
  launch has had a connection to port 1119 and has none any more. The
  connections are read from `/proc` on Linux, where a game's sockets belong
  to its own process under Wine, and from `GetExtendedTcpTable` on Windows.
  A table that cannot be read counts as unknown, never as a closed
  connection.
- It also goes when the game exits, and after three minutes, so a game that
  never logs on cannot hold back every later launch. A game still loading
  after that may read the next launch's ticket. With **Ask in the
  game** the connection stays open until the user picks an account, so the
  next launch may wait that long. The launch phase reads Logging in
  meanwhile, and the log says which of these ended the wait.
- `Logs/Aurora.log` names each step of the logon, but the game keeps it in
  memory until much later, so it cannot tell when the logon ends.

### WoW account

One Battle.net login can hold several WoW accounts. The game asks which one to
use unless `GAME_ACCOUNT` names it, as the Battle.net app writes it with
`REGION`, for example `GAME_ACCOUNT=WANDERER` and `REGION=EU`.

- The logon's `LogonRecord` lists the login's game account handles. For each
  WoW handle, `GetGameAccountInfo` (method 201 of
  `bnet.protocol.account.v2.client.AccountService`, hash `0x22dc2464`) returns
  the name the game knows the account by. This is the same call the game's own
  account choice makes.
- The lookup runs after the session and game tickets are saved, so a failure
  never costs a sign-in or a launch. A failed lookup keeps the last list of the
  same login. It is never treated as an empty list.
- The list is kept in `accounts.json` beside the session and removed on sign
  out. The choice is kept in the settings by the login's account id and names
  the WoW account by its id, never by its place in the list.
- A sole account is passed without asking. With several, the sidebar shows the
  choice beside "Signed in". Its default is "Ask in the game", which leaves the
  game's own question. A chosen account that is gone, or another login, falls
  back to that question and never to another account.
- The bridge gets `--game-account <name> <region>` before the game's path and
  writes both values next to the ticket, as Scuffle does itself on Windows.
  Without a choice `GAME_ACCOUNT` is removed, so one from an earlier start
  cannot linger.

The device fingerprint is derived from a 64-byte seed under
`HKCU\...\Battle.net\Identity`. Scuffle creates it if the prefix has none and
keeps it afterwards. See [docs/device-id.md](docs/device-id.md).

### Several Battle.net accounts

Scuffle keeps one renewable session per Battle.net account. One of them is
active, and every Play uses the active one. The sessions live in the data
directory:

```text
session/
  session.lock          one lock for renewals, sign-ins, switching, sign-outs and the migration
  history.jsonl         credential events, without credentials or account ids
  active                the key of the active login
  game-token.dpapi      the game ticket, only between a renewal and the game's start
  .launch-*             what one launch and its bridge tell each other, with the game ticket in .ticket
  logins/<key>/
    session.dpapi       the renewable ticket, protected with DPAPI
    web-session.dpapi   the sign-in window's cookies for this account, protected with DPAPI
    login-ticket.dpapi  what a browser sign-in handed back, protected with DPAPI
    login.json          its number and its BattleTag, when Battle.net sent one
    accounts.json       its WoW accounts, as described above
```

- **Key.** A login is keyed by the Battle.net account id from the logon's
  `LogonRecord`, the same id `game_accounts` in the settings uses. It is never
  keyed by the email, and the email is never stored. Only a session from an
  older Scuffle whose account id was never read uses the key `unknown`. Its
  first renewal reads the id and renames the folder. A folder without
  `session.dpapi` is not a login. Folders are `0700` and files `0600` on
  Linux, and every ticket is DPAPI-protected as before.
- **Label.** The sidebar names a login by its BattleTag, taken from the
  `LogonRecord` field that has the form `Name#1234`. Without one it is
  "Account 1", "Account 2" and so on. The number is chosen when the login is
  added and kept, so a sign-out never renames the others. The BattleTag stays
  in `login.json` and is never written to the settings.
- **Active.** `active` holds the active key and is written atomically. When it
  is missing or names a login that is gone, the login with the lowest number is
  active. With one login that is always the one.
- **Launch.** A launch takes the session lock, reads the active login once, and
  uses that login for the renewal, the game ticket and the WoW account choice.
  Switching only rewrites `active` under the same lock, so it can never swap the
  session of a launch in progress. The sidebar also offers no switching while a
  launch is between Play and Running. A running game already holds its ticket.
- **Renewal.** Each renewal checks that the logon's account id is the login's
  key before it saves anything. A different id counts as a rejected session. A
  rejected session starts the browser sign-in for that login, which replaces its
  tickets. Until then the login stays listed and active, so a cancelled sign-in
  never makes Play use another account. When the browser signs in to another
  account, that account is saved as its own login and becomes active, the folder
  of the ended one is deleted, and the launch stops with a message naming both. Play therefore never starts an account other than
  the one the sidebar shows.
- **Adding.** **Add account…** runs the sign-in. The redirect ticket goes
  to one `VerifyAuthToken` and is then dropped. The new session is saved under
  the id that logon returns and becomes active. Signing in again to an account
  that is already listed replaces its session and keeps its number and choices.
  The sign-in window starts from an empty browser. The user's own browser, when
  still signed in to Battle.net, skips the form and returns a ticket
  for the account it knows. So adding does not open that browser. The page
  offers **Copy link**, for a private window, and **Open in browser**. It reads
  the account id that today's tickets end in, as in `EU-<hex>-314159265`, and
  refuses a ticket for a listed account before it is used. A ticket of another
  shape goes through as before. The first sign-in and a sign-in that Play asks
  for open the browser as before and skip this check.
- **Signing out.** **Sign out of this account** deletes the active login's
  folder and nothing else. The next login by number becomes active. The WoW
  account choice in the settings stays, as it does today.
- **Per client.** Clients do not remember the account they were last played
  with. The sidebar shows one active account, and Play uses it. A per-client
  account would either switch the sidebar whenever another client is selected or
  start a game as an account the sidebar does not show. Both make it harder to
  see which account a Play uses.

The sidebar's sign-in row is the switcher. Signed out it reads "Not signed in"
with **Sign in**, as before. Signed in it reads "Signed in" with the active
login's label as a menu. The menu lists every login with the active one
checked, then **Add account…** and **Sign out of this account**. The WoW account
row below shows the active login's WoW accounts.

#### Migration

A session from an older Scuffle is `session.dpapi` and `accounts.json`
directly in `session/`. Scuffle moves it while it holds the session lock, the
same lock an older Scuffle renews under, so the two never interleave. Its key is
the owner in `accounts.json`, or `unknown` without one.

1. The new login's folder is created, and `accounts.json` and `login.json` are
   written into it. A folder without a session is not a login yet.
2. `session.dpapi` is renamed into the folder. This rename is the commit.
3. The old `accounts.json` is deleted.

A crash before the rename leaves the old session in place, and the next start
repeats the steps. A crash after it leaves a complete login and an old
`accounts.json`, which the next start deletes. No ticket is used or renewed by
the migration, so the user stays signed in. Every read of the logins migrates
when it can take the lock. While another process holds it, or while the move
fails, the old session is listed and renewed in place under the same key. A session that an older Scuffle writes
later, after a new sign-in, is newer and replaces the login with its key.
Going back to an older Scuffle afterwards needs a new sign-in.

## Runtime

| | Linux | Windows |
| --- | --- | --- |
| Game | Proton through `umu-run`, found at the standard paths | native |
| Bridge | the Windows bridge inside the Wine prefix | none, Scuffle does its work in `runtime/windows.py` |
| Prefix | one Scuffle prefix, shared by all clients | none |
| Registry | the prefix's `HKCU` | the user's `HKCU` |

The bridge does DPAPI protection, the device fingerprint, the registry write
and the game start. Proton discovery scans native, Flatpak and Snap Steam
(including extra libraries from `libraryfolders.vdf` and
`STEAM_EXTRA_COMPAT_TOOLS_PATHS`), Heroic, Lutris, Bottles and
`~/.local/share/umu/compatibilitytools`. When no Proton build is found at
startup, the window queues an informational banner pointing at
**Settings › Launch**.

On Linux every running game shares one pressure-vessel container, so the prefix
has one `wineserver`. Each `wineserver` keeps the registry in memory and writes
all of it back to the prefix's files. Two of them on one prefix, as separate
containers had, each overwrote the other's changes. Every game start therefore
sets `UMU_CONTAINER_NSENTER=1`. umu then starts its launcher service in a new
container, and a game that starts while that container runs is sent into it
with `proton runinprefix` through `steam-runtime-launch-client`. The service's
name comes from the prefix's path, so only Scuffle's own games join.

- A game that joins runs with the environment of the container it joins,
  since umu passes none of its own on. The client's own launch variables
  reach only the game that started the container, and so does a wrapper that
  the game has to run inside, such as gamescope. GameMode wraps each game's
  `umu-run` on the host and so works for each game. The joining game's output still
  goes to its own run log.
- umu looks for the service five times, a second apart, before it starts a
  new container. umu offers no way to start the service without that search,
  so Scuffle starts umu before the sign-in is done, as described below.
- A game from an older Scuffle runs in a container without the service. A
  new start then gets a container of its own, as before.

### Starting quickly

On Linux most of the time from Play to the game's process used to go to
starting Wine for every single bridge request and to umu's search. Two things
shorten it.

- **One bridge for a sign-in.** Starting and stopping Wine takes about a
  second, and a renewal makes four requests, a renewal of an expired session
  ten. The bridge's `--serve` mode answers requests on its pipes until its
  input closes. `WineBridge.session()` keeps one such process for a whole
  sign-in, and a request outside a session has a process of its own.
- **The container starts ahead.** `runtime/ahead.py` starts `umu-run` together
  with the renewal. Two Wine sessions must not share the prefix, since each
  writes its own copy of the registry back. Proton takes `pfx.lock` in the
  prefix before it touches the prefix or starts Wine, so Scuffle holds that
  lock until the ticket is saved and the bridge has let go of the prefix.
  `umu-run` takes the same lock for a moment before its search. Scuffle
  therefore takes it when the first line of the search is in the run's log.

The game starts ahead only with a saved session and no game running, since a
game that joins a container does not take the lock. The lock is not what keeps
a game from starting too early. The renewal saves the game's ticket as
`game-token.dpapi`, and only when the sign-in is done does it move to the name
this launch's bridge was given. A bridge that did not wait finds no ticket and
ends, and the launch then starts the game as without this. The same holds when
Scuffle ends in the middle of a sign-in and the lock goes with it.

When the sign-in fails or needs the user, when the logon is still in the login
queue after ten seconds, or when the WoW account changed with the renewal,
Scuffle ends the waiting container before Wine starts in it. For the user and
the queue it ends the kept bridge too, and the next request starts another. A
kept bridge that died while idle is replaced the same way, so a renewed ticket
is not lost to it.

`scuffle.log` says for each launch how long the sign-in, the start of the
game's process and its logon took. `tools/measure_launch.py` shows every step.

### A game window nobody sees

WoW starts its logon only once its window has been the active one. Under
Wine's Wayland driver a window that opens on another workspace never is, so the
game sat at the login screen until the user went there. The bridge therefore
gives such a window Wine's foreground for a few milliseconds. The game then
logs on by itself, as it does in front of the user.

- **Only when the user is in no game.** The bridge waits until the game answers
  messages and one second more. A window in front of the user has become active
  by then and is left alone. When another program of the prefix shows a window
  of a game's size, nothing happens either, whatever Wine calls active.
- **Only with the Wayland driver.** There the foreground is Wine's own matter,
  and the compositor keeps the user's focus where it is. The X11 driver passes
  the change on to the window manager, which could pull the user out of what
  they are doing. The bridge reads the driver Wine runs with from its registry.
  The variables Scuffle sets do not tell, since a game can join a container that
  started with others, and Proton can lack the driver or not use it.
- **How.** Wine gives a new window the foreground when its program asks, and
  lets the program that has it pass it on. The bridge takes it with a window of
  its own that never shows, passes it to the game, waits until the game has
  taken it, and takes it back with a second such window. It never joins the
  game's input and sends the game no key or click.
- **What is left.** A user who comes to the window within those milliseconds
  has to leave and enter it once more, or click it. A game that is busy at that
  moment takes the foreground when it is done, so the time is longer then. One
  busy for more than 30 seconds keeps it. A window that Wine takes for
  active although nobody sees it is not helped. Sway did that in tests, and
  Hyprland did not.
- **What was tried first.** Vulkan's mailbox mode without `present_wait` let a
  hidden game draw, but on Hyprland it still did not log on. Joining the input
  queues with `AttachThreadInput` worked, but it clears the game's key state
  and waits for the game while joined.

Smart App Control and other Windows code integrity policies block unsigned
programs, and the bridge is one. On Windows Scuffle therefore does the same
work itself through `ctypes` and `winreg`, following `bridge/*.c` field for
field. CPUID runs from a few bytes of machine code, since Python has no way to
issue the instruction. Under Wine the C bridge and the Python port produced the
same fingerprint bytes, and each decrypted what the other protected.

A packaged Scuffle that ships the bridge runs it from a copy in `bin` inside
its data folder, since a packaged build's own folder can go away when Scuffle
exits while the bridge still waits for the game. The copy's name carries its
content hash, so an update never replaces a bridge that a running game still
uses.

### Closing a game

While a game runs, its main button reads **Close game**. Holding Shift turns it
into **Force quit**. A game that Scuffle did not start, for example one left
from an earlier window, counts too. A worker lists the processes at most every
2 seconds, so the window never waits for it.

- Close asks the game's visible windows to close, as their close button does.
  The bridge's `--close-game <path>` finds the game by its file, comparing the
  volume and file index, because Wine shows one file under different drive
  letters and several clients name their executable `Wow.exe`. It exits with
  0 when it asked, 3 when the game runs without a window, and 4 when none runs.
  On Windows Scuffle makes the same comparison itself.
- On Linux the game's `wineserver` lives in its pressure-vessel container. The
  bridge joins it through `nsenter` into the game's user and mount namespaces,
  with the game's own Wine and its Wine and display variables. Since all games
  share that container, one call reaches every game of the client.
- Force quit sends `SIGKILL` to the game process. It is found by its first
  argument and its folder, so the bridge and `umu-run`, which name the game in
  their arguments, are left alone. They exit when the game is gone. On Windows
  Scuffle ends the process through the handle it checked the file with, so
  its ID cannot pass to another process in between.
- A game without a window cannot be asked, so Close ends it as Force quit
  does. WoW hangs like this after the user quit it: it writes its settings and
  saved variables, destroys its window and device, and then can run for hours
  without exiting. The one cause found so far is described under "Launch
  options". Such a game also counts as running and holds back updates.
  Close of a game that is still starting ends it the same way, which is what
  the user asked for.
- A game that has not quit 20 seconds after Close asked its window gets a
  banner that points at Force quit.

## Linux packaging

Linux has two packages. The Nix package wraps the app with `SCUFFLE_BRIDGE`,
`umu-launcher`, `util-linux` and `steam-run-free` from nixpkgs. The AppImage is for distributions
without Nix and is built by the same flake, `nix build .#appimage`.

The AppImage holds nothing from the Nix store. Its parts are prebuilt for
portability, and each is fetched by hash in `packaging/appimage/default.nix`:

| Part | Source |
| --- | --- |
| Python 3.14 | python-build-standalone, built against glibc 2.17 |
| Qt and PySide6 6.12 | the `manylinux_2_34` wheels, the version the Nix and Windows packages use |
| xcb helper libraries | Debian 12 packages, for Qt's X11 plugin |
| umu-launcher 1.4.4 | its release zipapp, the version nixpkgs wraps |
| the bridge | the Nix mingw build, a Windows program |
| the AppImage runtime | the static type2 runtime, which needs FUSE but not libfuse2 |

The build runs in the Nix sandbox, so the same commit yields the same file, and
`nix build .#appimage --rebuild` confirms it. The wheels set the glibc baseline
at 2.34: Ubuntu 22.04, Fedora 35, Debian 12, current Arch and SteamOS 3.
python-appimage and linuxdeploy were the alternatives. They collect libraries
from the build machine, which on NixOS are Nix's own and need its newer glibc.
An AppImage of a Nix closure carries Nix's glibc and graphics stack, so Qt
would not find the host's OpenGL drivers, and it is several times larger.

Only the Qt parts Scuffle uses are kept: QtCore, QtGui, QtWidgets, the X11,
Wayland and offscreen platforms, desktop themes, input methods, and SVG icons
and images. The sign-in window adds Qt WebEngine from its own wheel with the
Qt Quick, QML, network and printing libraries it loads, its
`QtWebEngineProcess`, resources and page languages. It makes the AppImage
144 MB instead of 45 MB, and as a mount it costs nothing at start. The build fails if a kept library needs a Qt or xcb helper library
that is not bundled. The xcb helpers sit next to Qt's libraries, where the
plugins' `RPATH` finds them, so the AppImage sets no `LD_LIBRARY_PATH` that the
browser or the game would inherit. Everything else comes from the host and is
part of every desktop: glibc, libstdc++, libxcb, libxkbcommon, the Wayland
client libraries, fontconfig, OpenGL, GLib, D-Bus, zstd and the CA
certificates. The engine also needs NSS, ALSA, libgbm, udev and a few X11
libraries. Without one of them it does not load, and Scuffle signs in through
the user's browser. libxkbcommon-x11 is not bundled, since it must come from the same
release as the host's libxkbcommon. A mismatched pair crashes the X11 plugin.

`AppRun` stops with a message that names the file when its Python or the
bridge is missing. It starts the bundled Python with `-I -B`, so the user's Python variables
and packages stay out and no bytecode is written. The bytecode is compiled at
build time with unchecked hashes. `AppRun` sets `APPDIR` to its own folder and
`SCUFFLE_BRIDGE` to the bridge inside it, and puts its `usr/bin` first on
`PATH`. It leaves `APPIMAGE` as the runtime set it, so Scuffle can name its own
file. The configuration, data and cache folders are the XDG ones, as with the
Nix package, so a user can switch between the two.

The AppImage's mount lasts as long as Scuffle's process, since the runtime
unmounts it when the last holder of its keepalive pipe exits and Scuffle's
children do not inherit that pipe. The bridge and umu-run wait for the game,
which can outlive Scuffle, so neither runs from the mount:

- A `SCUFFLE_BRIDGE` inside `APPDIR` runs from the copy in `bin` inside the
  data folder, as the Windows package's bridge does. The Nix store stays, so
  the Nix package's bridge runs in place.
- umu-run is bundled, preferred over a system one as in the Nix package, and
  found by `find_umu` on `PATH`. `usr/bin/umu-run` starts the AppImage file
  again with `SCUFFLE_APPRUN=umu-run`, which gives umu-run a mount of its own
  for as long as it runs, and `AppRun` then runs the zipapp with the bundled
  Python. An extracted copy, such as appimage-run's, is not a mount point and
  runs in place. Without the zipapp it exits with a message that names it,
  which Scuffle shows. umu-run downloads the Steam Linux Runtime on first use,
  as it does elsewhere.

`nsenter` comes from the host's util-linux, which every target distribution
installs. Closing a game joins the same pressure-vessel container as with Nix,
where umu-run runs inside one more FHS container. Without `nsenter` the close
fails with a message that points at Force quit.

`--appimage-extract-and-run`, for systems without FUSE, deletes the extracted
copy when Scuffle exits, so a game started from it should end before
Scuffle does. On NixOS the Nix package is the one to use. appimage-run's
environment lacks libzstd and needs it added to run the AppImage.

## Launch options

Each client has its own game arguments, stored by client code. They apply on
Linux and Windows. The toggles cover arguments that the current clients list in
their own usage text (`Wow.exe -help`): `-d3d12` or `-d3d11`, `-windowed` or
`-fullscreen`, `-console`, `-nosound`, `-compat` and `-nodriverext`. Extra
arguments are split like a shell command line, with backslashes kept for
Windows paths. Scuffle sets `-launcherlogin`, `-uid` and `-initialgamemode`
itself, so the extra arguments may not contain them. Extra arguments that
repeat or contradict a toggle are passed as typed, since a word may be another
argument's value, and the page points them out. The game gets
`-launcherlogin -uid <uid>`, the user's arguments and then the game mode. The
product configuration's `launch_arguments` are left out. Several clients,
among them Classic, Classic Era and their PTRs, publish `-launch`, and current
games stop on it with "CommandLine Parse Error" before their window opens.

On Linux, global options shape the game process:

| Option | Effect | Notes |
| --- | --- | --- |
| GameMode | `gamemoderun` before `umu-run` | gamemode stays active while umu-run waits for the game. Left out when `gamemoderun` is missing |
| MangoHud | `MANGOHUD=1` | pressure-vessel imports the host's MangoHud Vulkan layer. The `mangohud` wrapper's `LD_PRELOAD` would only reach umu-run |
| Wayland | `PROTON_ENABLE_WAYLAND=1` | offered when the chosen Proton build reads it |
| HDR | `PROTON_ENABLE_HDR=1` | offered when the chosen Proton build reads it |
| Proton log | `PROTON_LOG=1`, `PROTON_LOG_DIR=<data>/logs` | Proton writes `steam-battlenet.log`. Scuffle's quiet `WINEDEBUG` is left out so Proton picks its channels |

The game command is the user's wrapper command, `gamemoderun`, `umu-run`, the
bridge and `Wow.exe`, in that order. Its environment is the inherited one, then
Scuffle's defaults, the toggles, the global variables and the client's own
variables. `WINEPREFIX`, `PROTONPATH`, `GAMEID`, `WOW_BROKER_PIPE` and
`UMU_CONTAINER_NSENTER` are applied last and cannot be overridden. Prefix creation and bridge calls get neither the
wrappers nor the user's variables. The options are checked before the session
is renewed, so a missing wrapper never spends a sign-in. On Windows only the
arguments apply.

With Wayland on, by the toggle, `PROTON_ENABLE_WAYLAND` or `PROTON_USE_WAYLAND`,
Scuffle adds `VK_KHR_present_wait2` to `VKD3D_DISABLE_EXTENSIONS` and keeps what
the user has there. As a DirectX 12 game quits, vkd3d-proton waits without a time limit until
the last frame was shown. Mesa's `vkWaitForPresent2KHR` never returns on Wayland
when the window is gone by then, so WoW stayed behind without a window. Without
the extension vkd3d-proton uses `vkWaitForPresentKHR`, which Mesa ends after a
moment. The price is that vkd3d-proton also does without
`VK_EXT_present_timing`, which it uses only together with the newer wait. DXVK
does not read the variable, so DirectX 11 is not covered. The addition can go once
[Mesa's wait](https://gitlab.freedesktop.org/mesa/mesa/-/issues/14674) is fixed
in the versions people use.

An option that cannot work with the chosen build or on this machine is greyed
out and shown off in the settings, while its saved choice is kept. Wayland and
HDR variables are harmless to a build that does not read them, and the
game starts without GameMode when `gamemoderun` is missing, so a setting the
user cannot change never blocks a launch. When the game does not start and any
launch option is set, the message says the options may be the cause, since the
wrappers' output is not kept.

Invalid launch options in the settings file are dropped and reported in the
window instead of stopping the start. The report comes before the Proton notice.

## Shortcuts

### One Scuffle per user

The process that shows the window holds `window.lock` in the data folder for
its whole life and answers on a local socket. That is a Unix socket in
`$XDG_RUNTIME_DIR`, or a named pipe on Windows, named after a hash of the data
folder. Every start first tries the lock. A start that finds it taken sends its
request to the socket and ends. A plain start brings the window to the front.
A shortcut's start asks the window to play. Both sides prove they know
`window.key`, a random secret in the data folder with owner-only permissions,
so another user cannot drive the window. The lock goes with the process, so a
crashed window never blocks the next start. Its leftover socket is removed by
the next owner of the lock. A window that holds the lock but does not listen
yet gets 30 seconds. So the library, the download queue and the session are
only ever used by one process, and a shortcut never fights a running window
for the library lock. The other commands, such as `update` or a plain `play`,
hold the same lock while they run and refuse to start while a window holds it.
A `play` lets go of it when it no longer waits for its game's logon, and
`play --wait` waits for the game's exit without it. Otherwise a game that hangs
after the user quit it would keep the window, the one place to close it, from
opening.
`clients` only reads and needs no lock.

### What a shortcut runs

A shortcut runs `scuffle play <client> --shortcut`. Classic Era's desktop
actions add `--mode`, and Steam's entry adds `--wait`. Without a window to hand
over to, the process becomes the window's process but keeps the window hidden,
and presses Play itself. The window's own Play then checks for an update,
renews the session and starts the game, so a shortcut behaves exactly like the
button. The window shows itself, on the client's page, as soon as it has
something to say: a sign-in page, an update it queued, an unfinished download
or update, a client that is not installed, or a start that failed. Once shown,
it stays open as a normal window. A hidden process quits once the game runs,
or with `--wait` once it has exited, which keeps Steam showing the game as
running. A window that took over a shortcut with `--wait` keeps the
connection open and answers when the game has exited. Its first answer names
the game's executable, so a shortcut whose window closes before the game keeps
waiting on the game's process itself. A shortcut for a game
that already runs starts nothing and waits for that game.

The command has to survive upgrades.

- A wrapper around an extracted bundle, such as the `scuffle-bin` AUR package,
  sets `SCUFFLE_EXEC` to its own path, such as `/usr/bin/scuffle`.
- Under an AppImage it is `$APPIMAGE`, the image's own file. The program
  itself runs from a temporary mount.
- The packaged Windows build uses its own `Scuffle.exe`.
- A Nix store path changes with every upgrade and goes with garbage
  collection. The Nix wrapper also puts its store folder first on `PATH`. So
  Scuffle walks `PATH` for a `scuffle` outside the store (`NIX_STORE_DIR`, by
  default `/nix/store`) that resolves to the program running, such as
  `~/.nix-profile/bin/scuffle` or `/run/current-system/sw/bin/scuffle`.
  Without one, as with `nix run`, it uses the program's own path.
- A development run uses `python -m scuffle`.

### Entries and markers

On Linux the entry is `scuffle-<client>.desktop` in
`$XDG_DATA_HOME/applications`, with its icon in the hicolor theme under the same
data folder at 48, 64, 128 and 256 pixels. The icon is the client's tile drawn
in code. Its `TryExec` hides the entry once the program is gone. On Windows a
link in the Start menu's `Scuffle` folder points at `Scuffle.exe` with an
icon file in the data folder. Windows' own shell object writes it through
PowerShell, to a temporary name that is then renamed into place.

Scuffle removes only files that carry its marker for that client: the
`X-Scuffle-Client` key in a desktop entry, a `tEXt` chunk named `Scuffle`
in every PNG it writes, including Steam artwork, and the `--shortcut` argument
in a Windows link or a Steam entry. A file with the same name but no marker is
neither replaced nor removed. Uninstalling a client removes its launcher entry.
Its Steam entry stays, since Steam may be running. It then opens the window on
the uninstalled client.

### Steam

Steam keeps non-Steam games in `userdata/<account>/config/shortcuts.vdf`, a
binary VDF file. Scuffle finds Steam at `~/.steam/steam`, `~/.steam/root` or
`Steam` in the data folder, or through the registry on Windows, and changes the
file of every account that signed in there. Flatpak's Steam cannot start host
programs and is not looked for.

- The parser keeps every key and value as raw bytes, so writing a parsed file
  gives back the same bytes. A field of a type whose length it does not know
  stops the change before anything is written.
- Steam holds the list in memory and writes it back while it runs, which would
  drop the change. Scuffle looks for this installation's `steam` process by
  its path inside the Steam folder and asks the user to quit Steam first. A
  Steam it misses can only undo the change, since Steam writes its own complete
  list.
- Every account's file is read and checked before the first one is written.
  The new file must keep every other entry byte for byte. The old file is
  copied to `shortcuts.vdf.scuffle-backup` and the new one is written to a
  temporary file and renamed into place, with the old file's permissions.
- Scuffle's entry is appended with the next free index and the fields Steam
  writes for a non-Steam game. Its app ID is Steam's own derivation, the CRC32
  of the quoted program and the name with the high bit set, which also names
  the portrait, wide and icon artwork in `config/grid`. Artwork the user chose
  in Steam has no marker and is kept.
- Removal takes out only Scuffle's entries for that client and leaves the
  other entries' indexes as they are.

## Settings and state

Settings live in the platform's configuration directory. Credentials live in
the platform's data directory with owner-only permissions and DPAPI protection.
The settings file is written under a lock, since the window and a move on the
download worker can save at once. The settings page changes the folder only
through Choose…, never from its field, so an older field cannot undo a move.
Settings include the installation folder, region (inferred from the system
timezone on first start when no `settings.json` exists yet), locale, bandwidth limit, the
clients listed, the consent to automatic updates, each client's launch options
and, on Linux, the Proton build with its launch options. `extra_clients` holds the test and other clients chosen
for the list, `hidden_clients` the clients left out of it, live ones too, and
`show_other_clients` whether other public clients that are not installed appear.
A client with a download stays listed until the download is gone. Client codes
the catalog does not know are kept, since discovery can find them again. An
installed client the catalog does not offer now still gets a row in Settings, so
it can be shown again after it was hidden. Entries that cannot be a product code
are dropped when loading. The consent to automatic updates follows the same
rules: only `true` turns the switch on, an entry that cannot be a product code
is dropped, and a malformed failure record is dropped.

The settings page has five sections: General for the folder, region,
language, notifications and the tray, Clients for the three categories,
Downloads for transfer controls, Launch for the Proton build and the Linux
launch options, and Diagnostics for bug reports.
`SettingsPage.add_launch_widget` and `add_download_row` add further settings to
those sections.

The download manager writes `downloads.json` atomically in the data directory.
It records the installation root and each unfinished job's client, kind, status
and error in queue order. Completed and cancelled jobs are omitted. A different
installation root does not inherit the queue. On startup, unfinished jobs return
paused unless `resume_downloads` is enabled. Failures remain visible. Progress
is read from the pending plan and stored-object inventory, never from saved UI
counters. Missing or unreadable plans leave progress unknown until resume.

A job or a move that meets an error Scuffle did not foresee, such as a product
configuration of another shape, fails with a message like any other, and the queue
goes on. So does an automatic update after which the settings cannot be saved. A
damaged record of the installation does not keep the queue from opening either.

Only the first install into a folder creates an installation. Once the queue has
seen one there, a folder without it means that its drive is away, perhaps with
its empty mount point left, and a new installation would fill another disk. Jobs
then fail and ask the user to connect the drive, and the log keeps the error
behind it. A folder the user may not read is no such case, and the job says so.
After the user deleted the folder, a restart of Scuffle lets an install create it
again.

Waiting jobs can move up or down. Pause all and Resume all use the same queue
lock as individual controls and worker transitions. A resume requested while a
running transfer is stopping takes effect after it stops, and is saved at once.
A check of an installation looks for a pause before each object and file, so it
stops soon in a small one too. `pause_while_playing`
holds new downloads too, and remembers which jobs it paused. User pauses and
cancellations remove that ownership. A job resumed by hand runs during the game.
An automatic update of the same client that comes later still waits. The last
game's exit resumes only the remaining owned jobs. Closing the window stops the
queue before waiting for its active transfer.

Downloads settings accept a whole MB/s limit, with 0 for unlimited, and 1 to 64
connections, applied when the next CDN client is created. Invalid numeric types
fall back to defaults and out-of-range integers are clamped. Both automatic
resume and pausing during games default to off. Running progress keeps the
percentage, time, speed and size fields through warm-up and stalls, using
"Estimating…" for unavailable time and speed. Rates of at least 10 MB/s use
whole MB/s. The queue total uses all known remaining sizes and the current rate,
with an explicit qualification when paused jobs need to resume.

## Automatic updates

### What counts as an update

A client is behind only when Blizzard publishes another build config or product
config for it. Blizzard republishes the CDN configuration of the same build
several times a day as archives are added, and the shared keyring changes with
Retail. Neither changes a game file, so `update_available` does not count them.
`refresh_published` records them instead, and a new CDN hosts row as well: it
writes the new configurations to `Data/config`, then `.build.info`, then the
client's state, in the order an update activates. A crash in between leaves
`.build.info` ahead of the state. The download manager rewrites it from the
installed states when it opens the folder, before its worker starts, without
the network and whatever Blizzard publishes by then. A client with a damaged
state keeps its row. The refresh runs after the update
check has posted its answer, for the folder that check read, through
`DownloadManager.refresh_published`, which takes the folder only between jobs
and keeps the worker from starting one meanwhile. A busy queue, a pending
update or a network failure leaves it to the next check. Play never waits for
it.

A plan is keyed by the product, build config, region and locale only, so an
update that does run for the same build keeps its plan instead of planning a
million objects again. A complete plan from an earlier version, signed with the
whole snapshot, is recognized by the same fields. A plan is signed only once
every object it needs is in it, and cleanup refuses while an installed client's
plan is unsigned or names another build, as a check can leave behind.

### Rules for automatic updates

The update check runs on start, every 30 minutes and from **Check now** in the
tray. Its answer goes to `DownloadManager.enqueue_automatic` for every installed
client that is behind. The queue itself decides, under its lock, so no caller
can skip a rule:

- **Consent.** `auto_update` covers the live clients, less those in
  `auto_update_except`. A test or other client needs its own entry in
  `auto_update_extra`. A live client's own choice also turns the switch on, so
  **Always update automatically** from a notification or the client page turns
  on all live clients at once, as the user was asked.
- **One job per client.** Any job of the client stays, also a paused or failed
  one. The only exception is a failed automatic update whose wait is over.
- **Failures.** A failed automatic update writes its client, its version and
  the time to `auto_update_failures` under the queue lock, before anything can
  queue it again, and saves the settings right after. The same version is not
  queued automatically for three hours. A newer version is. A time in the future
  comes from a clock that was wrong and counts as no failure. Each failure is one
  run that went from running to failed, so it is notified once by the existing
  failure notification, with the library's own message, such as the free space
  needed. **Try again** is an ordinary `enqueue` and is never held back.
- **No connection.** A lost connection is no failure, since a computer that wakes
  up often has none for a moment and nobody is there to press **Try again**.
  `cdn.connection_failed` tells it from an answer by a server, a certificate
  that does not verify, damaged content and a disk problem. The job goes back to the queue and starts again after 10
  seconds, then 30, 60, 120 and 300, and every 300 from then on. Progress
  between two losses starts the waits over. Other downloads go first meanwhile.
  A download the user started still fails at once and offers **Try again**.
- **No drive.** An automatic update that fails because the drive of the
  installation is away says so once and is not written to `auto_update_failures`.
  The first update check with the drive back queues it again.

An automatic job is an ordinary `update` job with `automatic` set and the version
it was queued for, both kept in `downloads.json`. It shares the queue's order,
speed limit, connections, pause and resume. On a restart it comes back queued
while the consent still holds, since the user agreed to it in advance. Pausing
or resuming it by hand clears `automatic`. It is then the user's update, which
waits for the user after a restart and runs while a game does when resumed. A
withdrawn consent pauses the client's automatic job the same way.

### Waiting for games

A running client compacts the shared segments in `Data/data`. It moves objects,
shortens segments and writes new indexes. A manual update writes the store
while a game runs and relies on the store following those moves. The objects it
has not published yet are not among them, so the update fails at its next write
and **Try again** fetches them again. An automatic one must not take that
chance without the user present. So an automatic job never writes while any
game of the installation runs, not only its own client's.

The queue holds it through the same machinery as `pause_while_playing`.
`set_playing` says whether a game of the folder runs or starts, and
`_apply_holds` pauses each waiting or running job a game holds and resumes the
ones it held before. `pause_while_playing` holds every job, `set_playing` only
the automatic ones, and the user's own pauses stay as they are in both. A held
job reads **Waiting for games** and starts by itself after the last game.

Three checks keep it off the store:

- The window calls `set_playing` from the first phase of a start, before the
  game reads anything, and from its process scan every 2 seconds, which also
  finds games Scuffle did not start.
- The job looks itself, so it never depends on the window. Under the library
  lock and before anything is planned it lists the processes with
  `Library.running_games`. Before each manifest, object and staged file it
  stores, it looks again at most every second. Right before it publishes the indexes it
  looks once more without that limit, through the updater's `may_publish`. A
  game found any of these ways holds it as `set_playing` would, and it stops as
  a pause does. Everything it stored stays for the resume. The same goes when
  the updater itself refuses to replace the files of a client whose game started
  since the last look. A manual update fails there and asks to close the game,
  unless the user paused it meanwhile.
- The cleanup after it refuses while any client runs, as before.

A game can still start between two checks, so at most the object in flight is
stored after it. Nothing is activated and no index is published while a game
runs. The job resumes when the window's scan finds no game, which it reports on
every scan, so a hold the job set itself is released too.

### Playing ahead of an automatic update

An automatic update was not the user's request, so it never stands between the
user and the game. Until it publishes, an update only adds objects to the store,
and the installed build stays whole. `Library.playable` says so from
`pending.json`: no update, or one that is still preparing or downloading. The
`activating` phase is written before the indexes are published, and a retry of
an activation that a crash interrupted carries `replacing` in every phase, since
some files may already be the new build's.

The worker decides to activate in `DownloadManager._may_activate`, under the
queue lock that `set_playing` takes too. A Play that holds the update first
stops it there. Otherwise the decision marks the client as activating, and Play
finds that after its hold, waits as **Updating** until the activation is done,
and then checks for updates and starts as usual. While
the client's automatic update is queued, running or held and the client is
playable, its page, its shortcut and the tray offer Play. Play holds the update
from its first phase through `set_playing`, skips the check for a newer build
and starts the installed one. The update carries on after the last game. A game
that compacts the newest segment meanwhile can cut off objects the update has
not published, which the store forgets and the update fetches again. Blizzard
may refuse an old build at login during a real patch, and then the update is the
way back in.

Planning checks for a pause every 16384 entries and at the end of each list, so
a hold stops it within moments. The plan loses its signature before it is filled, so an interrupted
plan describes no build and the file check plans the installed one for itself.

Any other job of the client, and an update that has begun to replace the
installed build, still offer no Play. The launcher refuses an unplayable client
too. When Play's own check finds a newer build while the update check has just
queued an automatic update for it, the start goes ahead of that update instead
of turning it into the user's own.

### Starting at sign-in

**Start Scuffle when I sign in, in the tray** writes an entry that runs
`scuffle --tray`, with the same command as a shortcut. On Linux it is
`$XDG_CONFIG_HOME/autostart/scuffle.desktop` with the key
`X-Scuffle-Autostart=true`. On Windows it is the value `Scuffle` under
`HKCU\Software\Microsoft\Windows\CurrentVersion\Run`, marked by its
`--tray` argument as links are by `--shortcut`. The setting is read from the
entry itself, not from the settings file. Turning it off removes only an entry
with the marker. Turning it on refuses to replace one without it and says so
under the setting.

`--tray` hides the window into the tray as closing it with `keep_in_tray`
does. A tray bar that starts after Scuffle gets 20 seconds. After that the
window shows when there is still no tray, so there is never a process the user
cannot reach. A later start with `--tray` hands `{'tray': true}` to the running
window, which stays where it is.

## Diagnostics

`diagnostics.report` builds a plain-text report from the settings, the library,
a copy of the queue and the window's last update check. `scuffle diagnostics`
builds it from the saved settings and `downloads.json` instead. The window
builds it on a worker thread, since it asks `umu-run --version` with a five
second limit and reads the library, and copies it to the clipboard. The
settings page's note confirms the copy.

Each part is collected on its own. A part that raises becomes one line naming
the error type, never its message, so a missing Proton, umu-run, log or
library leaves the rest intact. Windows leaves out the runtime and the Proton
log, since the game starts directly and Proton writes the only log.

Privacy holds in three layers.

- What is read: the session, the game ticket and the credential history are
  never opened. Only the WoW account list is read, to learn the names and ids
  to remove. Launch option variables and wrapper arguments appear by name
  only. Desktop entries and Steam files are never read.
- What is kept from the Proton log: its last 10 lines from the final 64 KB,
  without lines that mention a token, a ticket or a game account.
- What the finished text loses: query strings of addresses, values after
  names such as `ST`, `WEB_TOKEN` and `GAME_ACCOUNT`, ticket shapes, emails,
  BattleTags, long base64 or hex runs with a digit, the home folder in either
  separator style as `~`, the user name, account names and account ids. The
  user name and account names are replaced as whole words. The ids are
  replaced as whole numbers, outside version strings. Lines are shortened to
  300 characters only after this, so a cut never hides part of a secret from
  the patterns.

## Notifications and tray

`ui/notifications.py` shows desktop notifications. `ui/tray.py` holds the tray
icon and its menu, which the window fills from its own state on every refresh.

### Notifications

- On Linux a notification goes to `org.freedesktop.Notifications` on the
  session bus, so it shows without a tray and the desktop's do-not-disturb
  applies. PySide6's QtDBus cannot marshal the `uint32` that `Notify` takes, so
  Scuffle sends it with `jeepney`, a pure-Python D-Bus library.
- The connection stays open for the whole run. KDE and dunst send a click only
  to the connection that showed the notification. The `default` action of a
  known notification id opens the window on its client. Any other action key
  counts only when that notification offered it, and goes to the window with
  its client.
- All D-Bus work runs on a thread of its own with a 5 second reply timeout, so
  a missing bus, a missing service or a hung one never holds up the window. A
  failure falls back to the tray icon's message, or to nothing, and the next
  notification connects again. A body is escaped when the service reads markup.
- On Windows the tray icon shows the notification, which the system turns into
  a toast that follows Focus assist.
- Nothing is shown for the client the active window shows, or for downloads
  while the Downloads page is open. **Show notifications** turns them all off.

What counts:

| Event | Detected by |
| --- | --- |
| A download finished or failed | the job's status going from running to done or failed, seen by a download manager listener on the thread that changed it. A failure removed later, or one restored on start, is not a new one |
| A new version | the update check. `announced_updates` in the settings keeps the last version announced per client, so each version is announced once, also across restarts. A client that updates automatically is not announced. Without consent the notification has the buttons **Update now** and **Always update automatically** |
| An automatic update finished | as a finished download, titled with the version it reached |
| A start that failed, or a needed update | the same results the window's banner shows. They matter for a start from the tray |
| A crash | a file in the game folder's `Errors` folder newer than the start, or a non-zero exit code from the game (written by the bridge on Linux, or read from the game process on Windows). A Force quit is never a crash |

### Tray

The icon is created on every desktop, and it counts as reachable only while
`QSystemTrayIcon.isSystemTrayAvailable()` is true, which a tray bar that starts
later can change. Its menu has Show Scuffle, the current download with Pause all and Resume all,
when the next update check runs with Check now, up to five installed and listed clients by last
play, and Quit. The check's timer is precise, so the minutes it shows are the ones left. A client's entry
reads as the main button would, Play, Sign in and play or Update, and runs the
same `MainWindow.start`. It is greyed out while the client has a job, is
starting or running, and during a sign-in, when the window locks the other
clients too. A sign-in started from the tray shows the window.

With `keep_in_tray`, closing the window hides it while the tray is available.
Downloads and games carry on. While hidden and completely idle, the window slows
its refresh timer from 1 second to 60 seconds and updates the tray menu on
`aboutToShow`, returning to 1 second as soon as work starts or the window opens.
A hidden window turns off quitting on the last
closed window, so a closing menu cannot end the process. A timer checks the
tray every 5 seconds while the window is hidden and shows the window when the
tray went away, so there is never a process the user cannot reach. Quit in the
tray, Ctrl+C and a terminate request all close the window through the same
close handling as before: the queue stops, the running transfer pauses, and the
settings are saved. Without a tray the setting is greyed out with the reason,
and its saved choice is kept.
