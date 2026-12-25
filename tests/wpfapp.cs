// A WPF app for tests, right of every monitor and never activated. WPF draws its controls itself, so in the background
// nothing says which one has the focus. A letter marked on a button presses it without Alt too, in any window.
//
// wpfapp.exe DEFAULT [asks]
//     main window     "_Bold", "_Delete files", a button named DEFAULT, which is the default one, "Discard draft", which
//                     is disabled, a check box "_Erase disk", a link "Remove account", a list, a field "Title", a field
//                     "Notes" with a button "Discard" on its middle, a menu with "_Remove all", and two buttons that say
//                     "Delete" only in a text: one has no name, the other that of its object
//       "Confirm"     with asks: a dialog that says "Delete 3 files?", with "_Yes", "_No" and a field "Name"
// It prints its window handles as one JSON line, then "pressed ..." for each press and "Title: ..." for each change of
// a field, until stdin closes. A line "focus Title" on stdin gives that control the focus, which it confirms: when UI
// Automation does it, Windows brings the window in front.
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Documents;
using System.Windows.Input;
using System.Windows.Interop;

class Command { }

class WpfApp {
    static readonly Dictionary<string, IInputElement> named = new Dictionary<string, IInputElement>();

    static void Say(string line) { Console.WriteLine(line); Console.Out.Flush(); }

    [DllImport("user32.dll")]
    static extern IntPtr SetFocus(IntPtr window);
    [DllImport("user32.dll")]
    static extern int GetWindowLong(IntPtr window, int index);
    [DllImport("user32.dll")]
    static extern int SetWindowLong(IntPtr window, int index, int value);

    static IntPtr Handle(Window window) { return new WindowInteropHelper(window).Handle; }

    static void Focus(IInputElement element) {
        SetFocus(Handle(Window.GetWindow((DependencyObject)element)));
        Keyboard.Focus(element);
    }

    static Button Push(object content, string says, Panel where) {
        Button b = new Button { Content = content, Margin = new Thickness(4), Padding = new Thickness(8, 4, 8, 4) };
        b.Click += delegate { Say("pressed " + says); };
        where.Children.Add(b);
        named[says] = b;
        return b;
    }

    static TextBox Field(string name, Panel where) {
        TextBox field = new TextBox { Width = 200, Height = 30, Margin = new Thickness(4) };
        AutomationProperties.SetName(field, name);
        field.TextChanged += delegate { Say(name + ": " + field.Text); };
        where.Children.Add(field);
        named[name] = field;
        return field;
    }

    static Window Around(Panel inside, string title, double top) {
        double left = SystemParameters.VirtualScreenLeft + SystemParameters.VirtualScreenWidth + 100;
        Window window = new Window { Title = title, Content = inside, Left = left, Top = top, Width = 460, Height = 420,
                                     WindowStartupLocation = WindowStartupLocation.Manual, ShowActivated = false,
                                     ShowInTaskbar = false };
        // Windows lets a new program come in front with the first focus it takes, and any program once nobody has
        // touched the PC for a while, but not a window with this style.
        window.SourceInitialized += delegate {
            SetWindowLong(Handle(window), -20, GetWindowLong(Handle(window), -20) | 0x08000000);  // WS_EX_NOACTIVATE
        };
        return window;
    }

    static Panel Controls(string theDefault) {
        Panel all = new WrapPanel();
        Push("_Bold", "Bold", all);
        Push("_Delete files", "Delete files", all);
        Push(theDefault, theDefault, all).IsDefault = true;
        Push("Discard draft", "Discard draft", all).IsEnabled = false;
        CheckBox check = new CheckBox { Content = "_Erase disk", Margin = new Thickness(4) };
        check.Click += delegate { Say("pressed Erase disk"); };
        all.Children.Add(check);
        named["Erase disk"] = check;
        Hyperlink link = new Hyperlink(new Run("Remove account"));
        link.Click += delegate { Say("pressed Remove account"); };
        all.Children.Add(new TextBlock(link) { Margin = new Thickness(4) });
        named["Remove account"] = link;
        ListBox list = new ListBox { Width = 120, Height = 60, Margin = new Thickness(4) };
        ListBoxItem one = new ListBoxItem { Content = "one" };
        list.Items.Add(one);
        list.Items.Add("two");
        all.Children.Add(list);
        named["one"] = one;
        Field("Title", all);

        Grid grid = new Grid();
        Field("Notes", grid);
        Push("Discard", "Discard", grid).HorizontalAlignment = HorizontalAlignment.Center;
        all.Children.Add(grid);

        MenuItem file = new MenuItem { Header = "_File" }, remove = new MenuItem { Header = "_Remove all" };
        remove.Click += delegate { Say("pressed Remove all"); };
        file.Items.Add(remove);
        Menu menu = new Menu();
        menu.Items.Add(file);
        all.Children.Add(menu);

        StackPanel picture = new StackPanel();
        picture.Children.Add(new Border { Width = 40, Height = 10 });
        picture.Children.Add(new TextBlock { Text = "Delete" });
        AutomationProperties.SetAutomationId(Push(picture, "the one with a picture", all), "picture");
        FrameworkElementFactory text = new FrameworkElementFactory(typeof(TextBlock));
        text.SetValue(TextBlock.TextProperty, "Delete");
        Button made = Push(new Command(), "the one from a template", all);
        made.ContentTemplate = new DataTemplate { VisualTree = text };
        AutomationProperties.SetAutomationId(made, "template");
        return all;
    }

    [STAThread]
    static void Main(string[] args) {
        Window main = Around(Controls(args[0]), "Overshoulder test app (WPF)", 60), question = main;
        if (args.Length > 1) {
            Panel inside = new WrapPanel();
            inside.Children.Add(new TextBlock { Text = "Delete 3 files?", Margin = new Thickness(4) });
            Push("_Yes", "Yes", inside);
            Push("_No", "No", inside);
            Field("Name", inside);
            question = Around(inside, "Confirm", 120);
        }
        main.Loaded += delegate {
            if (question != main) { question.Owner = main; question.Show(); }
            Say("{\"main\": " + Handle(main) + ", \"question\": " + Handle(question) + "}");
        };
        Thread orders = new Thread(delegate() {
            for (string line; (line = Console.In.ReadLine()) != null; ) {
                string name = line.Substring("focus ".Length);
                main.Dispatcher.Invoke(new Action(delegate { Focus(named[name]); }));
                Say(line);
            }
            Environment.Exit(0);
        });
        orders.IsBackground = true;
        main.ContentRendered += delegate { orders.Start(); };
        new Application().Run(main);
    }
}
