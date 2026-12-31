# The gate

`bash gate/test.sh` runs on every pull request and passes on any machine with Python 3.13 or newer, Git and `zstd`. It
never contacts Proxmox or the lab: a `Lab` issue proves what only they can show.

## Where a test goes

| Tier | What it tests | How |
| --- | --- | --- |
| `unit/` | Every decision and odd case | Calls the code with plain values and in-memory fakes. All files share one process |
| `integration/` | One boundary to a real program, such as Git or Ansible | In a temporary directory: one normal path and its likeliest failure |
| [`proofs/`](proofs/README.md) | One issue's evidence | Either way. Runs only while `proofs/active` lists it |

Start in `unit/`. A unit test that needs a real program shows that the code lacks an interface: give it one, and pass in
a fake. `run.py` fails a unit test that starts a program or uses the network, and a test file outside the three tiers.

## Writing one

- Test what would hurt if it broke: a decision, a refusal, a failure and what it leaves behind. Each test names a fault
  that would make it fail, and no other test would catch.
- Leave out tests that repeat the code, check that a file contains some text, or check what Ansible or Python does.
- Add an odd case as a row in an existing test.
- An expensive setup, such as an Ansible run, happens once in `setUpClass` and its tests share the result.
- A fix's test goes at the lowest tier that fails without the fix.
- A fake is a Python class in `gate/fake/` that keeps its state in memory and has the methods of the interface it
  stands in for. There is one for each interface, shared by every test. When the lab shows that the real system behaves
  differently, correct the fake and add the unit test that it hid.
- `fake/ansible.py` follows the steps of `ansible/playbooks/`: change both together. Tests of the engine's commands get
  a whole guest with every fake from `unit/guest.py`. The guest of `integration/harness.py` runs the real programs.
- Tests of `labrack` get a cluster of two nodes, and an SSH connection to one, from `unit/cluster.py`.
- A catalog app adds its manifest and render cases. The engine's own tests cover installing, updating and restoring.

## Time

The unit tier takes seconds and the whole gate about two minutes. Each run prints its slowest tests. When a change makes
the gate much slower, make the expensive tests cheaper, by moving their cases to `unit/`, before raising CI's limit.

The tests run with the Python of the engine's pinned Ansible, which `python.py` builds as a guest would and keeps in
`~/.cache/labrack-gate`.

## Running part of it

```bash
bash gate/test.sh gate/unit/test-run.py            # one file
bash gate/test.sh gate/unit/test-run.py -k refuses # the tests in it whose name contains "refuses"
```
