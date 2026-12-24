namespace MachineControl.Windows;

/// Ends a message loop that has its own thread, however far its start has come.
/// Disposal can overtake a slow start: the thread then never enters its loop,
/// and still cleans up what it had installed. Holds its lock only to post.
internal sealed class DesktopLoopLatch
{
    private readonly object _gate = new();
    private Action<Action>? _post;
    private bool _closed;

    /// On the owned thread, just before its loop. False means that the owner is
    /// already gone. `post` queues work to that loop and must not block;
    /// `subscribe` runs only if the loop will.
    internal bool Open(Action<Action> post, Action? subscribe = null)
    {
        lock (_gate)
        {
            if (_closed) return false;
            _post = post;
            subscribe?.Invoke();
            return true;
        }
    }

    /// From any thread. Dropped before the loop opens and after it ends.
    internal void Post(Action action)
    {
        lock (_gate) Send(action);
    }

    /// By the owner. An open loop gets `end`; one not yet open never opens.
    internal void Close(Action end)
    {
        lock (_gate) { _closed = true; Send(end); }
    }

    /// On the owned thread, after its loop or a failed start.
    internal void Ended(Action? unsubscribe = null)
    {
        lock (_gate) { _closed = true; _post = null; unsubscribe?.Invoke(); }
    }

    private void Send(Action action)
    {
        try { _post?.Invoke(action); }
        catch (InvalidOperationException) { } // The loop's window is gone.
    }
}
