//! A small Paintbot policy: shoot the nearest enemy in sight, otherwise walk to a
//! heart the team doesn't own. The guide (../guide.md, "Coglet policies") lists every
//! event field and command.
use coglet_guest_rust::cbor::{Reader, Writer, events};
use coglet_guest_rust::{Context, Host, HostError, coglet};
use std::fs;

/// The `id` in manifest.json.
const ID: &str = "coglet:7061696e74626f742d737461727465722d636f676c65742d2d2d2d2d2d2d2d2d";
/// Files under /data last for the match. Statics don't: every step starts a new instance.
const MEMORY: &str = "/data/memory";

type Point = (i64, i64);

#[derive(Default)]
struct View {
    me: Vec<i64>,
    gear: Vec<i64>,
    agents: Vec<i64>,
    hearts: Vec<i64>,
}

fn ints(mut list: Reader) -> Result<Vec<i64>, HostError> {
    (0..list.array()?).map(|_| list.int()).collect()
}

fn read_view(mut payload: Reader) -> Result<View, HostError> {
    let mut view = View::default();
    for _ in 0..payload.map()? {
        let key = payload.text()?;
        let value = payload.item()?;
        match key {
            "self" => view.me = ints(value)?,
            "gear" => view.gear = ints(value)?,
            "agents" => view.agents = ints(value)?,
            "hearts" => view.hearts = ints(value)?,
            _ => {}
        }
    }
    Ok(view)
}

fn distance2(a: Point, b: Point) -> i64 {
    (a.0 - b.0).pow(2) + (a.1 - b.1).pow(2)
}

/// Where to shoot and where to walk.
fn decide(view: &View, goal: &mut usize) -> (Option<Point>, Option<Point>) {
    let (id, team, me) = (view.me[0], view.me[1], (view.me[2], view.me[3]));
    let gun_range = view.gear[0];

    // Rows of agents: visible, x, y, hp, team, carrying, misting, radar.
    let target = view
        .agents
        .chunks_exact(8)
        .filter(|a| a[0] == 1 && a[3] > 0 && a[4] != team)
        .map(|a| (a[1], a[2]))
        .filter(|enemy| distance2(me, *enemy) <= gun_range.pow(2))
        .min_by_key(|enemy| distance2(me, *enemy));

    // Rows of hearts: x, y, owner, capturing team, capture ticks, contested, points. Keep one
    // goal until the team owns it, and start teammates from different hearts.
    let hearts: Vec<&[i64]> = view.hearts.chunks_exact(7).collect();
    if hearts.get(*goal).is_none_or(|heart| heart[2] == team) {
        let mut open: Vec<usize> = (0..hearts.len()).filter(|i| hearts[*i][2] != team).collect();
        open.sort_by_key(|i| distance2(me, (hearts[*i][0], hearts[*i][1])));
        *goal = match open.len() {
            0 => id as usize / 2 % hearts.len().max(1), // own them all: guard one
            // Teammates have every other id.
            count => open[id as usize / 2 % count.min(3)],
        };
    }
    (target, hearts.get(*goal).map(|heart| (heart[0], heart[1])))
}

#[coglet(raw)]
pub fn wake<H: Host>(ctx: &mut Context<'_, H>, bytes: &[u8]) -> Result<(), HostError> {
    for event in events(bytes) {
        let event = event?;
        match event.kind {
            // Sent once, with the first view. Keep what you need of it in /data.
            "paintbot.map" => {}
            "paintbot.view" => {
                let view = read_view(event.payload)?;
                let mut goal = fs::read_to_string(MEMORY)
                    .ok()
                    .and_then(|text| text.parse().ok())
                    .unwrap_or(usize::MAX);
                let (target, walk) = decide(&view, &mut goal);
                fs::write(MEMORY, goal.to_string()).map_err(|_| HostError::InvalidArgument)?;

                // Map keys go shortest first, then alphabetically: walk before shoot.
                let mut args = Writer::new();
                args.map(walk.is_some() as usize + target.is_some() as usize);
                for (name, point) in [("walk", walk), ("shoot", target)] {
                    if let Some((x, y)) = point {
                        args.text(name).array(2).int(x).int(y);
                    }
                }
                ctx.emit_raw(
                    ID,
                    "paintbot.command",
                    &args.into_bytes(),
                    ctx.logical_time + 1_000_000,
                    event.correlation_id,
                )?;
            }
            _ => {}
        }
    }
    Ok(())
}
