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
