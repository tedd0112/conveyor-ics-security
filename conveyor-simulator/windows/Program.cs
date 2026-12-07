using System.Diagnostics;
using System.Net.Http;
using System.Text.Json;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace ConveyorSimulator;

internal static class Program
{
    [STAThread]
    private static void Main()
    {
        ApplicationConfiguration.Initialize();
        using var instance = new Mutex(true, @"Local\ConveyorLabDesktop8765", out bool first);
        if (first)
            Application.Run(new SimulatorWindow());
    }
}

internal sealed class SimulatorWindow : Form
{
    private static readonly Uri Address = new("http://127.0.0.1:8765/");
    private readonly CancellationTokenSource closing = new();
    private readonly HttpClient http = new(new HttpClientHandler { UseProxy = false, AllowAutoRedirect = false })
    {
        Timeout = TimeSpan.FromSeconds(1),
    };
    private readonly WebView2 view = new() { Dock = DockStyle.Fill, Visible = false };
    private readonly Label status = new()
    {
        Dock = DockStyle.Fill,
        Padding = new Padding(30),
        TextAlign = ContentAlignment.MiddleCenter,
        Text = "Opening Conveyor Lab…",
        Font = new Font("Segoe UI", 12),
        ForeColor = Color.FromArgb(20, 42, 50),
    };
    private Process? ownedSimulator;
    private string? startupError;

    public SimulatorWindow()
    {
        Text = "Conveyor Lab";
        Size = new Size(1220, 820);
        MinimumSize = new Size(780, 560);
        StartPosition = FormStartPosition.CenterScreen;
        BackColor = Color.FromArgb(243, 246, 245);
        Controls.Add(view);
        Controls.Add(status);
        Shown += async (_, _) => await LoadSimulatorAsync();
    }

    private static string FindWorkspace()
    {
        for (var folder = new DirectoryInfo(AppContext.BaseDirectory); folder is not null; folder = folder.Parent)
        {
            if (File.Exists(Path.Combine(folder.FullName, "conveyor-simulator", "simulator.py")) &&
                File.Exists(Path.Combine(folder.FullName, ".venv", "Scripts", "python.exe")))
                return folder.FullName;
        }
        throw new InvalidOperationException("Keep the simulator executable in the project folder so it can find Conveyor Lab and its Python environment.");
    }

    private async Task<bool?> FindServiceAsync(CancellationToken token)
    {
        try
        {
            using var response = await http.GetAsync(new Uri(Address, "state"), token);
            if (!response.IsSuccessStatusCode)
                return false;
            using var body = JsonDocument.Parse(await response.Content.ReadAsStringAsync(token));
            var root = body.RootElement;
            return root.TryGetProperty("modbus_port", out _) && root.TryGetProperty("fault_mode", out _);
        }
        catch (Exception error) when (error is JsonException or InvalidOperationException)
        {
            return false;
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

    private async Task EnsureSimulatorAsync(string workspace, CancellationToken token)
    {
        bool? existing = await FindServiceAsync(token);
        if (existing == true)
            return;
        if (existing == false)
            throw new InvalidOperationException("Port 8765 is already in use by another application.");
        token.ThrowIfCancellationRequested();

        var launch = new ProcessStartInfo(Path.Combine(workspace, ".venv", "Scripts", "python.exe"))
        {
            WorkingDirectory = workspace,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardInput = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            StandardErrorEncoding = System.Text.Encoding.UTF8,
        };
        foreach (string argument in new[] { "-B", "-X", "utf8", Path.Combine(workspace, "conveyor-simulator", "simulator.py"),
                                            "--random-faults", "--exit-on-stdin" })
            launch.ArgumentList.Add(argument);
        ownedSimulator = new Process { StartInfo = launch };
        ownedSimulator.ErrorDataReceived += (_, error) =>
        {
            if (!string.IsNullOrWhiteSpace(error.Data))
                startupError = error.Data;
        };
        ownedSimulator.Start();
        ownedSimulator.BeginOutputReadLine();
        ownedSimulator.BeginErrorReadLine();

        var wait = Stopwatch.StartNew();
        while (wait.Elapsed < TimeSpan.FromSeconds(20) && !ownedSimulator.HasExited)
        {
            if (await FindServiceAsync(token) == true)
                return;
            await Task.Delay(250, token);
        }
        throw new InvalidOperationException(startupError ?? "The local simulator service could not start.");
    }

    private async Task LoadSimulatorAsync()
    {
        try
        {
            string workspace = FindWorkspace();
            string detector = Path.Combine(workspace, "outputs", "ICS Detector Desktop", "ICS Detector.exe");
            if (File.Exists(detector))
                Icon = System.Drawing.Icon.ExtractAssociatedIcon(detector);
            await EnsureSimulatorAsync(workspace, closing.Token);
            closing.Token.ThrowIfCancellationRequested();
            string profile = Path.Combine(workspace, "outputs", "Conveyor Simulator Desktop", "profile");
            var environment = await CoreWebView2Environment.CreateAsync(userDataFolder: profile);
            closing.Token.ThrowIfCancellationRequested();
            await view.EnsureCoreWebView2Async(environment);
            closing.Token.ThrowIfCancellationRequested();
            view.CoreWebView2.NavigationStarting += (_, navigation) =>
            {
                navigation.Cancel = !Uri.TryCreate(navigation.Uri, UriKind.Absolute, out var address) ||
                    address.Scheme != Address.Scheme || address.Host != Address.Host || address.Port != Address.Port;
            };
            view.CoreWebView2.NewWindowRequested += (_, requested) => requested.Handled = true;
            view.CoreWebView2.Navigate(Address.AbsoluteUri);
            status.Visible = false;
            view.Visible = true;
        }
        catch (Exception error)
        {
            if (!closing.IsCancellationRequested)
                status.Text = $"Could not open Conveyor Lab.{Environment.NewLine}{Environment.NewLine}{error.Message}";
        }
    }

    protected override void OnFormClosing(FormClosingEventArgs e)
    {
        base.OnFormClosing(e);
        if (e.Cancel) return;
        closing.Cancel();
        try
        {
            if (ownedSimulator is not null)
            {
                ownedSimulator.StandardInput.Close();
                ownedSimulator.WaitForExit(3500);
            }
        }
        catch (InvalidOperationException) { }
        catch (IOException) { }
    }

    protected override void OnFormClosed(FormClosedEventArgs e)
    {
        ownedSimulator?.Dispose();
        http.Dispose();
        base.OnFormClosed(e);
    }
}
