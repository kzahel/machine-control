namespace MachineControl.Windows;

/// Retries with doubling delays and a limit, then reports the last error.
internal static class BoundedRetry
{
    internal const int Attempts = 12;
    internal static readonly TimeSpan First = TimeSpan.FromMilliseconds(250);
    internal static readonly TimeSpan Longest = TimeSpan.FromSeconds(30);

    internal static async Task<T> RunAsync<T>(Func<T> attempt, Func<Exception, bool> retryable,
        CancellationToken cancellation, Func<TimeSpan, CancellationToken, Task>? wait = null)
    {
        wait ??= Task.Delay;
        var delay = First;
        for (var count = 1; ; count++)
        {
            cancellation.ThrowIfCancellationRequested();
            try { return attempt(); }
            catch (Exception error) when (count < Attempts && retryable(error)) { }
            await wait(delay, cancellation);
            delay = delay * 2 < Longest ? delay * 2 : Longest;
        }
    }
}
