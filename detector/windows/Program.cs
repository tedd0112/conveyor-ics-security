using System.Diagnostics;
using System.Net.Http;
using System.Text.Json;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace IcsDetector;

internal static class Program
{
    [STAThread]
    private static void Main(string[] arguments)
    {
        ApplicationConfiguration.Initialize();
        try
        {
            Application.Run(new DashboardWindow(DesktopOptions.Parse(arguments)));
        }
        catch (ArgumentException error)
        {
            MessageBox.Show(error.Message, "ICS Detector", MessageBoxButtons.OK, MessageBoxIcon.Error);
        }
    }
}

internal sealed record DesktopOptions(int Port, string Source, bool UseExisting, string[] Arguments)
{
    private static readonly HashSet<string> Options = new()
    {
        "--http-port", "--simulator-port", "--database", "--bundle", "--interface",
        "--client", "--server", "--modbus-port", "--tshark",
    };

    public static DesktopOptions Parse(string[] arguments)
    {
        var specified = new Dictionary<string, string>();
        for (int i = 0; i < arguments.Length; i += 2)
        {
            string key = arguments[i];
            if (!Options.Contains(key) || i + 1 == arguments.Length || arguments[i + 1].StartsWith("--") ||
                !specified.TryAdd(key, arguments[i + 1]))
                throw new ArgumentException($"Invalid desktop detector option: {key}");
        }
        string value = specified.GetValueOrDefault("--http-port", "8766");
        if (!int.TryParse(value, out int port) || port is < 1 or > 65535)
            throw new ArgumentException("Use a dashboard port between 1 and 65535.");
        string source = specified.ContainsKey("--interface") ? "Passive capture" : "Conveyor Lab";
        bool useExisting = specified.Keys.All(key => key == "--http-port");
        return new DesktopOptions(port, source, useExisting, arguments);
    }
}

internal sealed class DashboardWindow : Form
{
    private static readonly TimeSpan StartupTimeout = TimeSpan.FromMinutes(3);
    private readonly DesktopOptions options;
    private readonly Uri dashboard;
    private readonly WebView2 view = new() { Dock = DockStyle.Fill, Visible = false };
    private readonly Label status = new()
    {
        Dock = DockStyle.Fill,
        Padding = new Padding(30),
        TextAlign = ContentAlignment.MiddleCenter,
        Text = "Opening the live detector…",
        Font = new Font("Segoe UI", 12),
        ForeColor = Color.FromArgb(20, 42, 50),
    };
    private readonly CancellationTokenSource closing = new();
    private readonly HttpClient http = new(new HttpClientHandler { UseProxy = false, AllowAutoRedirect = false })
    {
        Timeout = TimeSpan.FromSeconds(1),
    };
    private readonly Queue<string> startupLog = new();
    private Process? ownedBackend;

    public DashboardWindow(DesktopOptions options)
    {
        this.options = options;
        dashboard = new Uri($"http://127.0.0.1:{options.Port}/");
        Text = "ICS Detector";
        Size = new Size(1220, 820);
        MinimumSize = new Size(780, 560);
        StartPosition = FormStartPosition.CenterScreen;
        BackColor = Color.FromArgb(243, 246, 245);
        Controls.Add(view);
        Controls.Add(status);
        Shown += async (_, _) => await LoadDashboardAsync();
    }

    private static string FindWorkspace()
    {
        for (var folder = new DirectoryInfo(AppContext.BaseDirectory); folder is not null; folder = folder.Parent)
        {
            if (File.Exists(Path.Combine(folder.FullName, "detector", "live_dashboard.py")) &&
                File.Exists(Path.Combine(folder.FullName, ".venv", "Scripts", "python.exe")))
                return folder.FullName;
        }
        throw new InvalidOperationException("The desktop app needs the project folder and its .venv Python environment.");
    }

    private async Task<string?> ReadSourceAsync(CancellationToken token)
    {
        try
        {
            using var response = await http.GetAsync(new Uri(dashboard, "api/state"), token);
            if (!response.IsSuccessStatusCode)
                return "";
            using var body = JsonDocument.Parse(await response.Content.ReadAsStringAsync(token));
            var root = body.RootElement;
            return root.TryGetProperty("source", out var source) && root.TryGetProperty("signals", out _)
                ? source.GetString() ?? "" : "";
        }
        catch (Exception error) when (error is JsonException or InvalidOperationException)
        {
            return "";
        }
        catch (HttpRequestException)
        {
            return null;
        }
        catch (OperationCanceledException) when (!token.IsCancellationRequested)
        {
            return null;
        }
    }

    private async Task EnsureBackendAsync(string workspace, CancellationToken token)
    {
        string? existing = await ReadSourceAsync(token);
        if (existing == options.Source && options.UseExisting)
            return;
        if (existing is not null)
            throw new InvalidOperationException($"Port {options.Port} is in use. Choose another port with --http-port.");
        token.ThrowIfCancellationRequested();

        var launch = new ProcessStartInfo(Path.Combine(workspace, ".venv", "Scripts", "python.exe"))
        {
            WorkingDirectory = workspace,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardInput = true,
            RedirectStandardError = true,
            RedirectStandardOutput = true,
        };
        launch.Environment["PYTHONUTF8"] = "1";
        launch.StandardErrorEncoding = System.Text.Encoding.UTF8;
        foreach (string argument in new[] { "-B", "-m", "detector.live_dashboard", "--exit-on-stdin" }.Concat(options.Arguments))
            launch.ArgumentList.Add(argument);
        if (!options.Arguments.Contains("--bundle"))
        {
            launch.ArgumentList.Add("--bundle");
            launch.ArgumentList.Add(Path.Combine(AppContext.BaseDirectory, "conveyor-detector-candidate-v1"));
        }
        ownedBackend = new Process { StartInfo = launch };
        ownedBackend.ErrorDataReceived += (_, error) =>
        {
            if (string.IsNullOrWhiteSpace(error.Data)) return;
            lock (startupLog)
            {
                startupLog.Enqueue(error.Data);
                if (startupLog.Count > 5) startupLog.Dequeue();
            }
        };
        ownedBackend.Start();
        ownedBackend.BeginOutputReadLine();
        ownedBackend.BeginErrorReadLine();

        var wait = Stopwatch.StartNew();
        bool reportedSlowStartup = false;
        while (wait.Elapsed < StartupTimeout && !ownedBackend.HasExited)
        {
            if (await ReadSourceAsync(token) == options.Source)
                return;
            if (!reportedSlowStartup && wait.Elapsed >= TimeSpan.FromSeconds(15))
            {
                status.Text = "Still opening the live detector…\n\nThe first launch can take a few minutes while the model loads.";
                reportedSlowStartup = true;
            }
            await Task.Delay(250, token);
        }

        bool exited = ownedBackend.HasExited;
        if (exited)
            await ownedBackend.WaitForExitAsync(token);

        string details;
        lock (startupLog) details = string.Join(Environment.NewLine, startupLog);
        StopOwnedBackend();
        string problem = exited
            ? $"The local detector stopped during startup (exit code {ownedBackend.ExitCode})."
            : "The local detector did not become ready after three minutes. Close this window and try again.";
        throw new InvalidOperationException(problem +
            (details.Length > 0 ? $"{Environment.NewLine}{Environment.NewLine}{details}" : ""));
    }

    private async Task LoadDashboardAsync()
    {
        try
        {
            string workspace = FindWorkspace();
            await EnsureBackendAsync(workspace, closing.Token);
            closing.Token.ThrowIfCancellationRequested();
            string profile = Path.Combine(workspace, "outputs", "live-dashboard", $"desktop-profile-{options.Port}");
            var environment = await CoreWebView2Environment.CreateAsync(userDataFolder: profile);
            closing.Token.ThrowIfCancellationRequested();
            await view.EnsureCoreWebView2Async(environment);
            closing.Token.ThrowIfCancellationRequested();
            view.CoreWebView2.NavigationStarting += (_, navigation) =>
            {
                navigation.Cancel = !Uri.TryCreate(navigation.Uri, UriKind.Absolute, out var address) ||
                    address.Scheme != dashboard.Scheme || address.Host != dashboard.Host || address.Port != dashboard.Port;
            };
            view.CoreWebView2.NewWindowRequested += (_, requested) => requested.Handled = true;
            view.CoreWebView2.Navigate(dashboard.AbsoluteUri);
            status.Visible = false;
            view.Visible = true;
        }
        catch (Exception error)
        {
            if (!closing.IsCancellationRequested)
                status.Text = $"Could not open the detector.{Environment.NewLine}{Environment.NewLine}{error.Message}";
        }
    }

    private void StopOwnedBackend()
    {
        try { ownedBackend?.StandardInput.Close(); }
        catch (InvalidOperationException) { }
        catch (IOException) { }
    }

    protected override void OnFormClosing(FormClosingEventArgs e)
    {
        base.OnFormClosing(e);
        if (e.Cancel) return;
        closing.Cancel();
        StopOwnedBackend();
    }

    protected override void OnFormClosed(FormClosedEventArgs e)
    {
        ownedBackend?.Dispose();
        http.Dispose();
        base.OnFormClosed(e);
    }
}
