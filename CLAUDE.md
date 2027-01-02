# Working rules for this app

These rules come from the owner of this app. They apply to every change, in every working session, in this app and in every app of
the same family, and in every app the owner creates later.

## Day and Night (a standing rule, 8 December 2026)

Every new page, section and feature must have its own Day look and its own Night look. This matters most for everything visual and
every graphic: 3D heads and landscapes, pictures and still pictures, icons and drawings made by the app, charts, panels, menus,
documents, ribbons and toolbars. One look must never serve for both, unless the owner has said so for that part.

- Design both looks before the part ships: its colours, its pictures, and the live picture shown where 3D cannot be drawn.
- Make the look follow the theme at once: when Auto turns the theme by itself, when the app is at rest and nobody touches it, and when
  a device drops a 3D canvas.
- Check both looks before every release: every word readable in each look, no Day panel left in Night, no Night panel left in Day, and
  nothing drawn the same in Day and in Night that ought to change.
- If it is unclear whether a part needs its own Day and Night looks, or what they should be, ask the owner first. Do not guess.

The owner's words: "Any new addition such as pages, sections, feature and especially anything visual and to do with graphics to my
apps must have both a Day and Night mode look and not only be set in one look for both unless specified by me. Please always ask me
first if unsure. Please make this a default rule for every single one of my apps and any future ones that I will create."

## Each app stands on its own (a standing rule, 27 December 2026)

Every app must work fully on its own. It never needs another app to open, to run, to be built or to be updated, not even one
of the owner's own apps. Anything that joins one app to another must be optional, and the app must work in full when the
other app is absent.

- Each app has its own code, its own data and its own settings. It never needs another app's data to work. Sharing with
  another app (a file, a link, or a cloud such as Lares) is a choice the person makes. Nothing breaks when it is refused
  or the other app is missing.
- Each app has its own Author Studio, written into its own code, with its own saved changes, its own change log and its own
  look by Day and by Night. The studios may work and behave alike, but no studio is shared between apps, and no app loads or
  calls another app's studio.
- A piece that began in another app (a panel, a module, a style, a scene) is kept as this app's own copy inside its own
  repository. Changing it in one app never changes another.
- An app is built only from files kept in its own repository. A build never fetches, clones or reads another app's
  repository. Bringing in a newer copy of a piece from another app is a separate step that is never required.
- An app that carries other apps inside it (Ingenium's app library, The Forge's apps) still opens and works in full when
  they are left out. A check or test of one app lives in that app's own repository.

The owner's words: "I want my apps to not have any dependencies on any other apps, not even the ones that I make. Everything
should always be optional and the apps be self sustained." And: "I don't want a shared Author Studio. I want each app to have
their own independant Author Studio that just works and behaves in the same manner as the one from the Author Studio."

## Every app downloads the same way (a standing rule, 29 December 2026)

Every app must be ready to download and install from GitHub in the same way as the owner's other apps, on every device it is built
for, from its very first build. Getting one app must never be harder than getting any other.

- Each build's page under Actions keeps the app itself under Artifacts, with a plain name made of the app's name and the device (for
  example clavis-mac, iter-windows, the-offline-project-fire-tablet), kept for as long as GitHub keeps it by default. Screenshots,
  photographs and logs may sit beside it, never in its place.
- Each build's summary gives the direct download link and the link to the Releases page.
- Each repository's Releases page holds the newest build for each device, named "<App> <version or build> for <device> (<date>)", as a
  full release (not a pre-release), marked the latest, with its install steps in its notes. The repository's front page opens with a
  download link for each device.
- A device the app cannot reach yet is named on the front page, with the reason (for example, a VPN on an iPhone needs Apple's paid
  developer membership).
- Before saying that an app or a new build is ready, open its newest build page and its Releases page on GitHub and check that each
  device's file is there and downloads. A new app's first release is not finished until this is true.

The owner's words (29 December 2026): "I want my apps ready for download and install in the same way that all of my other apps are
downloadable. This must be added into my rules and ways of working because why has it been days and I still can't get access to my
apps????? This is unacceptable. Fix this at the root so that this never happens again with any future apps." And: "Othello is another
app that is really hard to find to download and install. Please add the fix to it as well."

## Every edition follows every build (a standing rule, 30 December 2026)

Every build of an app is made into every edition of that app, from the same sources and in the same session, so that no edition
ever falls behind. This covers the master edition (the owner's own), the full edition, every gift edition, the demo edition, the
public sample, the committee demo, each edition's packages for every device it is made for, and the copies of the app that the
owner's other apps carry (The Offline Project's demonstrations, Ingenium's app library), which are refreshed as their own step.

- Each app's main repository keeps EDITIONS.md: every edition the app has, where it lives (repository, branch, file and devices),
  the build it is at, how it is made from a build, and how it is checked. A release brings every row of EDITIONS.md to the new
  build in the same session, and writes each row's new build into EDITIONS.md.
- A build is not complete until every edition in EDITIONS.md is at that build, checked, pushed and, where it is downloaded,
  checked to download. The report to the owner names each edition with its build.
- If an edition cannot be made in the session (for example a committee demo sealed with an access code that no repository holds),
  the report says so at once and asks the owner for what is needed. That edition's row says what it waits for, and the build is
  not called complete while it waits.
- Every summary to the owner ends with a private handoff prompt that lists every edition's build and anything left behind. It is
  sent to her and never committed.

The owner's words (30 December 2026): "I want the demo versions updated with every every build, the same for the gift versions and
other versions of the app. You have only been updating the Master edition, I need them all brought up current with the latest
updates." And: "I also want you to be mindful and thorough and actually update and make changes to all of the apps different
editions, their committee demos and the public sample demos as well as the Gift ediitons, the Full editions and the complete master
edition ... I want that to be fixed as soon as possible and for this issue to be resolved at the root so that it can't ever happen
again."

## Carried apps are always at their newest build (a standing rule, 1 January 2027)

An app that carries other apps inside it (Ingenium's app library and the demonstrations it carries; The Forge's apps) carries each
of them at that app's newest released build, in every edition that carries apps, and on every device the carrying app is built for:
the Mac (Apple silicon and Intel), Windows, iPhone and iPad, Fire and Android. Not only the master edition, and not only the Mac and
Windows.

- Each release of a carrying app begins by reading the newest released build of every app it carries (that app's Releases page and
  the branch its release was built from), and brings in each newer one before its page is built. Each copy is checked by its size
  and its SHA-256 fingerprint as it goes in. A copy that must be lean (a page cannot hold a full copy of an app that holds a full copy
  of it back) is made lean by the recipe EDITIONS.md names for it, and that recipe is checked against the copy it replaces.
- Every edition that carries apps, and every device build of it, is made from the same page in the same session, so that no
  edition and no device is left with an older copy.
- When the copies together are larger than GitHub keeps in one file (100 MiB), the repository keeps them beside the page in
  parts (Ingenium's carried files, The Forge's the_forge_parts), each with its length and fingerprint, and every device's build
  makes from them what its app needs, each part checked, so that no device is left without them.
- EDITIONS.md keeps a row for each carried app: the build carried, where it came from, and how it was checked. The release writes
  each row's new build there. A copy that is behind is named there as behind, with the reason, and the release is not called
  complete while it is.
- If a carried app's newest build cannot be read in the session (its repository out of reach, its release not yet published), the
  report to the owner says so at once, names the build still carried, and asks for what is needed.
- Two apps that carry each other (Ingenium carries The Forge; The Forge carries Ingenium) cannot both hold the other's newest build
  at once, since each new build of one is made after the other's. Each release carries the other's newest build released before it,
  and the report names which copy is now one build behind and when it moves.
- This works with the rule "Each app stands on its own": bringing in newer copies is a step of every release, separate from the
  build itself, and made from the other app's published build; the carrying app still opens and works in full without them.

The owner's words (1 January 2027): "I want Ingenium's copy inside of the Forge and all of the other apps' copies to be updated to
their latest versions inside of the Forge. I want all of the apps to also be updated to their latest versions inside of Ingenium as
well, that should be made the standard practice. Please make that a rule for both apps so that they are always properly updated and
always carry the latest apps for all of their editions, not just main editions and also for all of my devices, not just the mac and
windows."
