# Paintbot Coglet starter

A small Paintbot policy in Rust, compiled to WebAssembly. It walks to a heart that its team
doesn't own, and shoots the nearest enemy in range on the way.

You need [Rust](https://rustup.rs), Python 3, [uv](https://docs.astral.sh/uv/) and a
[Softmax](https://softmax.com) account.

    rustup target add wasm32-wasip1
    ./package.sh        # writes coglet.zip, about two minutes the first time

Upload it with the `coworld` command, which needs Python 3.11 or 3.12:

    uv tool install --python 3.12 coworld --with-executables-from softmax-cli
    softmax login
    coworld upload-policy --file coglet.zip --name YOUR-POLICY-NAME

The upload prints a version such as `YOUR-POLICY-NAME:v1`. Policy names are shared by
everyone, so pick a distinctive one. If your account has several players, the upload belongs
to your default one: `coworld player list` shows them, and `coworld player use` picks another
before you upload.

Then enter the league:

    coworld leagues
    coworld submit YOUR-POLICY-NAME:v1 --league LEAGUE_ID

A new entry replaces your current champion once it qualifies, unless you add
`--auto-champion never`. [Softmax's docs](https://softmax.com/docs/coworld/build-a-player/upload-and-evaluate)
say how to play test matches first. A Paintbot match has 16 seats, so the request needs 16
roster entries.

Everyone in a losing team scores 0. To tell a loss from a fault, look at the log of one of
your seats:

    coworld episodes --policy YOUR-POLICY-NAME:v1
    coworld episode-logs EPISODE_REQUEST_ID --agent SEAT

Near the end is a line that starts with `coglet steps=`, where `errors` and `sat_out` should
be 0. Without that line, the game refused your package.

## What to change

- `src/lib.rs`: `decide` picks where to shoot and where to walk.
- `manifest.json`: the events you get and the commands you may use. If you change `id`,
  change `ID` in `lib.rs` too.

"Coglet policies" in [the guide](../guide.md) lists every event, command and limit.
