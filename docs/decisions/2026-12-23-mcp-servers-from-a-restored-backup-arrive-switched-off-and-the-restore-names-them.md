# MCP servers from a restored backup arrive switched off, and the restore names them

Decided by: Bolin Chen (maintainer, @bolichen97)
Date: 2026-12-23

## Decision

MCP servers from a restored backup arrive switched off, as servers added on the page do; the restore names them, and servers that are already there unchanged stay as they are.

## Why

- The question asked: "Should MCP servers from a restored backup arrive switched off, as servers added on the page do?" The maintainer's answer: yes, and say which ones; the ones that are the same as those already there stay as they are.

How it reads where the answer is silent; this part describes how it is built and is not the maintainer's ruling:

- "Unchanged" means that every setting of the server is equal. Its on or off state is then this install's, not the backup's.
- A server that names a file or folder in Kiro Crew's own folder is not "unchanged": the restore can replace that file, so equal settings do not say that it runs the same thing. It arrives switched off and is named. The files are not compared.
- It holds for every restore that installs the backup's server list: a Replace, and a command line merge into an install that has none.
- An entry that only sets a timeout starts nothing and is left as it is.

## Evidence

- https://github.com/kirodotdev/KiroCrew/issues/58318#issuecomment-8024815130 -- the question and the maintainer's answer, posted by an agent.
- https://github.com/kirodotdev/KiroCrew/issues/58318 -- the issue.
- https://github.com/kirodotdev/KiroCrew/pull/58166 -- the change that first switched them off and named them.
