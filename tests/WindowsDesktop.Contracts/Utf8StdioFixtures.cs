using System.Diagnostics;
using System.Text;
using System.Text.Json;
using MachineControl.Windows;

/// The client's standard streams are UTF-8 even when the console is not.
internal static class Utf8StdioFixtures
{
    private const string Text = "\u00e9 \u4e16\u754c \ud83d\udc4b";

    /// Starts from a single-byte console encoding, as an SSH session does.
    internal static async Task Child(string mode)
    {
        Console.InputEncoding = Encoding.Latin1;
        Console.OutputEncoding = Encoding.Latin1;
        if (mode == "configured") Utf8Stdio.Configure();
        string text;
        try { text = await Console.In.ReadToEndAsync(); }
        catch (DecoderFallbackException) { Environment.ExitCode = 1; return; }
        var request = Contract.ParseRequest(text);
        Console.WriteLine(request.Text);
        Console.WriteLine(Contract.Serialize(request));
        Console.Error.WriteLine(request.Text);
    }

    internal static async Task RunAsync()
    {
        var raw = "{\"operation\":\"type\",\"text\":\"" + Text + "\"}";
        var escaped = JsonSerializer.Serialize(new { operation = "type", text = Text });
        if (!escaped.All(char.IsAscii)) throw new Exception("Escaped fixture must be ASCII");
        foreach (var bytes in new[]
        {
            Encoding.UTF8.GetBytes(raw),
            Encoding.ASCII.GetBytes(escaped),
            [.. Encoding.UTF8.Preamble, .. Encoding.UTF8.GetBytes(raw)],
        })
        {
            var reply = await Exchange("configured", bytes);
            if (reply.ExitCode != 0) throw new Exception("UTF-8 request failed: " + reply.Error);
            var lines = reply.Output.Split('\n', StringSplitOptions.TrimEntries);
            if (lines[0] != Text) throw new Exception("Request or reply text changed: " + lines[0]);
            if (!lines[1].All(char.IsAscii) || Contract.ParseRequest(lines[1]).Text != Text)
                throw new Exception("Serialized results must stay ASCII and keep their text");
            if (reply.Error.Trim() != Text) throw new Exception("Diagnostic text changed");
        }
        // Without the contract, a code page splits one character into two.
        var broken = await Exchange("unconfigured", Encoding.UTF8.GetBytes("{\"operation\":\"type\",\"text\":\"\u00e9\"}"));
        var received = Contract.ParseRequest(broken.Output.Split('\n')[1]).Text;
        if (received != "\u00c3\u00a9") throw new Exception("The code-page control case no longer reproduces: " + received);
        // An OEM byte is refused rather than typed as another character.
        var refused = await Exchange("configured", [.. "{\"operation\":\"type\",\"text\":\""u8, 0x82, .. "\"}"u8]);
        if (refused.ExitCode == 0 || refused.Output.Length != 0) throw new Exception("Invalid UTF-8 must be refused");
        Console.WriteLine("Client standard streams carry UTF-8 regardless of the console encoding");
    }

    private static async Task<(int ExitCode, string Output, string Error)> Exchange(string mode, byte[] input)
    {
        var start = new ProcessStartInfo(Environment.ProcessPath!)
        {
            UseShellExecute = false,
            // The child changes its console encoding; do not share this one.
            CreateNoWindow = true,
        };
        // The provider-process helper must decode the same way.
        Utf8Stdio.Redirect(start);
        if (Path.GetFileNameWithoutExtension(Environment.ProcessPath) == "dotnet")
            start.ArgumentList.Add(typeof(Utf8StdioFixtures).Assembly.Location);
        start.ArgumentList.Add("--utf8-stdio-child");
        start.ArgumentList.Add(mode);
        using var child = Process.Start(start) ?? throw new Exception("UTF-8 child did not start");
        try
        {
            using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(15));
            var output = child.StandardOutput.ReadToEndAsync(deadline.Token);
            var error = child.StandardError.ReadToEndAsync(deadline.Token);
            await child.StandardInput.BaseStream.WriteAsync(input, deadline.Token);
            child.StandardInput.Close();
            await child.WaitForExitAsync(deadline.Token);
            return (child.ExitCode, await output, await error);
        }
        finally
        {
            if (!child.HasExited) child.Kill(entireProcessTree: true);
        }
    }
}
