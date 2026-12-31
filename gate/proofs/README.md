# Proofs

A proof shows once that one piece of work does what it claims: a kill at every step, a race repeated many times, an odd
case that a review found. It is kept so that it can run again when a failure looks related, and it runs in the gate
only while [`active`](active) lists it.

- Write the proofs of your issue in `gate/proofs/issue-<number>/test-*.py`.
- Replace the lines of `active` with your own proofs, or remove them when your work has none. Leave every other proof
  file where it is.
- Run an earlier proof with `bash gate/test.sh gate/proofs/issue-<number>/test-<name>.py`.
- When a failure that a proof covered comes back, move that test into `gate/unit/` or `gate/integration/`, with a
  comment that names the failure.

A proof runs on a machine without the lab, like every test in `gate/`. What only the lab can show is the evidence of a
`Lab` issue.
