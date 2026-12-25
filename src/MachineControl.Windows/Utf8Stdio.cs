using System.Diagnostics;
using System.IO;
using System.Text;

namespace MachineControl.Windows;

/// Redirected standard streams carry UTF-8 in both directions. .NET otherwise
/// follows the console's code page: over SSH that is an OEM page, which split
/// one accented character into two and could not represent CJK or emoji.
internal static class Utf8Stdio
{
    // Refuse bytes that are not UTF-8 instead of acting on altered text. The
    // reader skips a byte-order mark, which some PowerShell callers send.
    private static readonly UTF8Encoding Input = new(encoderShouldEmitUTF8Identifier: true, throwOnInvalidBytes: true);
    private static readonly UTF8Encoding Output = new(encoderShouldEmitUTF8Identifier: false);

    /// A real console keeps its own encoding, so a person still reads it.
    internal static void Configure()
    {
        if (Console.IsInputRedirected)
            Console.SetIn(new StreamReader(Console.OpenStandardInput(), Input, detectEncodingFromByteOrderMarks: false));
        if (Console.IsOutputRedirected) Console.SetOut(Writer(Console.OpenStandardOutput()));
        if (Console.IsErrorRedirected) Console.SetError(Writer(Console.OpenStandardError()));
    }

    /// For a child whose redirected streams are UTF-8.
    internal static void Redirect(ProcessStartInfo start)
    {
        start.RedirectStandardInput = start.RedirectStandardOutput = start.RedirectStandardError = true;
        start.StandardInputEncoding = start.StandardOutputEncoding = start.StandardErrorEncoding = Output;
    }

    private static StreamWriter Writer(Stream stream) => new(stream, Output) { AutoFlush = true };
}
