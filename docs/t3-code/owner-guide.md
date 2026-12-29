# T3 Code on your phone and Mac

## First time

1. [Install T3 Code][5] from the App Store or Google Play. Open the private link I send you in our usual Claude conversation. Sign in with your own account to [T3 Connect][1], which connects your devices to the computers doing the work.
2. Open the phone app and sign in with the same account. When you see a [device approval code][1], send me the code privately in that Claude conversation. I’m the project’s technical lead, called the CTO. Never send a password or a sign-in code.
3. On your Mac, open the [T3 Code web app][1] from the link I give you. Sign in with the same account. Check the Mac’s code on your phone and approve it within ten minutes. Refuse any request you did not start. If I ask you to [add a work computer][1], open **T3 Connect** in the account menu. Choose **Add machine** only when its code matches the one I sent privately.

T3 arranges the connection and [Cloudflare carries the traffic][10]. Cloudflare could read it. Once I’ve set up Claude and Codex on the work computers, you won’t need to sign in to them again.

## Every day

T3 Code calls a conversation a [thread][2]. On Mac, open **Projects** beside Search and choose **All projects** and **All environments** to see every computer. On your phone, search the conversation list. Check **Settled**, **Snoozed** and **Settings → Archive** for older work. You’ll see coordinators as they move here. Today’s workers and reviewers still run outside the app.

Choose **New thread**, pick your project and [computer on Mac][6] or [phone][7], then choose Claude or Codex. Write what you want and send it.

[Stop][9] interrupts work and the helpers it started inside T3 Code. [Settle][2] puts a conversation aside until the next message. [Snooze][2] hides it while work continues. A question can bring it back early. **Never archive a coordinator’s conversation.** [Archive][2] blocks all messages until you undo it.

## When something needs you

Ask me to enable **Publish agent activity** on the work computer. This [shares project and conversation names, model and status with T3][11]. Keep private details out of both names. On your phone, turn on [Settings → Notifications → Device Notifications][3] and allow alerts. Ask me to send a test question while you have another app open. Alerts stay quiet while you’re looking at T3 Code. Open the conversation, choose or [write an answer][8] and submit it.

## When it does not work

Check for an unanswered question. Under [Settings → Environments][4], pick the computer and open **Details**. Tell me which step failed. If you lose your phone, tell me immediately.

In your usual Claude app, ask the guard who oversees the move to [bring the old way back](../runbooks/t3-code-seat-move.md). Wait for confirmation before sending work again.

[1]: https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/remote-access.md
[2]: https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/thread-sidebar.md
[3]: https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/mobile-notifications.md
[4]: https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/t3-connect-troubleshooting.md
[5]: https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/install.md
[6]: https://github.com/pingdotgg/t3code/blob/v0.1.18/apps/web/src/components/BranchToolbarEnvironmentSelector.tsx
[7]: https://github.com/pingdotgg/t3code/blob/v0.1.18/apps/mobile/src/features/threads/NewTaskDraftScreen.tsx
[8]: https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/question-attachments.md
[9]: https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/subagents.md
[10]: https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/internals/06_t3-connect.md
[11]: https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/telemetry.md
