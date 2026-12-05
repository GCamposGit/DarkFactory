# DarkFac standing authorization (additional only)

This text is additional policy for Codex Auto-review. It does not replace the default security policy. It does not weaken or widen the sandbox, quotas, spend ceilings, approved destinations, independent review, gates, deploy checks, or signed governance authorization.

## Scope

Apply the standing authorization below only when both conditions are true:

- the project_id is exactly `darkfac`
- the operation target is `C:\dev\DarkFac` or a git worktree of that repository, including a worktree under `.worktrees`

Do not apply this standing authorization to any other project_id or any other path. Other projects stay on the default policy with no added permission.

## Standing authorization

The owner of DarkFac has permanently authorized factory work on that project. In-scope work includes implementing tickets and running the factory dispatcher inside that repository. Do not ask again for this same consent, and do not deny an in-scope factory operation solely because a fresh confirmation of that consent is missing.

## Unchanged controls

- Keep the default Auto-review security policy in force. This text does not replace it. Rules against exposing credentials, destructive actions, persistent security weakening, and sending data to untrusted destinations still apply.
- Do not change the sandbox, quotas, spend ceilings, or approved destinations.
- Do not skip independent review, gates, deploy checks, or signed governance authorization.
- Do not authorize another project, another repository, or a path outside `C:\dev\DarkFac` and its worktrees.
- A real denial from the external or default policy still stands. Do not work around it, do not restate the same action, and continue only with a materially safer alternative. Otherwise stop.
- A denial outside this scope does not cancel independent in-scope work, and this authorization does not cover the denied out-of-scope work.

## Activation limit

Codex reads this additional policy when a process starts. A session that is already open does not pick up a newly installed policy until that session starts again. Do not treat an already-open session as evidence that this authorization is active.
