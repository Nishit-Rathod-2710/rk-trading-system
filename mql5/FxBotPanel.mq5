//+------------------------------------------------------------------+
//| FxBotPanel.mq5                                                    |
//| Display-only panel for the Gold Bot (fxbot) Python service.       |
//| It never places, modifies or closes trades itself.                |
//|  * reads   <Common>\Files\fxbot\status.txt (written by Python)     |
//|  * STOP ALL button writes <Common>\Files\fxbot\stop.flag           |
//|  * exports MT5 indicator values for the Python cross-check         |
//| Status lines: KV|key|value, POS|ticket|symbol|side|volume|open|   |
//| sl|tp|profit, SIG|symbol|time|outcome|reason. Unknown KV keys are |
//| ignored and missing keys are shown as "-".                        |
//+------------------------------------------------------------------+
#property copyright "Dwarkadhish NeuralStack Limited"
#property version   "2.00"
#property description "Gold Bot status panel and STOP ALL button (display only, never trades)"

input int  RefreshSeconds   = 2;     // how often to re-read the status file
input int  StaleSeconds     = 60;    // status older than this shows BOT OFFLINE
input int  MaxPositionRows  = 5;     // position rows shown; the rest are summarised as "+N more"
input int  MaxSignalRows    = 3;     // last-signal rows shown
input bool ExportIndicators = true;  // export EMA/ATR/MACD values once for the Python cross-check
input int  ExportBars       = 1500;  // bars to export
input int  FontSize         = 9;

#define PFX          "fxbot_"
#define ROW_PFX      "fxbot_r"
#define STATUS_FILE  "fxbot\\status.txt"
#define STOP_FILE    "fxbot\\stop.flag"
#define DEFAULT_NAME "Gold Bot"
#define MAX_SEG      60      // chart label text is kept short (MT5 truncates long object text)
#define LEFT_X       12
#define TOP_Y        26

bool   g_exported = false;
int    h_ema = INVALID_HANDLE, h_atr = INVALID_HANDLE, h_macd = INVALID_HANDLE;
string g_title = DEFAULT_NAME;
int    g_cw = 7;             // character width in pixels (Consolas is monospaced)
int    g_rh = 16;            // row height in pixels
int    g_maxch = 0;          // widest row this render, in characters
string g_used[];             // label names drawn this render
int    g_nused = 0;

// status file content
string g_keys[], g_vals[];
int    g_nk = 0;
string p_ticket[], p_symbol[], p_side[], p_vol[], p_open[], p_sl[], p_tp[], p_pl[];
int    g_np = 0;
string s_symbol[], s_time[], s_outcome[], s_reason[];
int    g_ns = 0;

//+------------------------------------------------------------------+
int OnInit()
  {
   EventSetTimer(MathMax(1, RefreshSeconds));
   MeasureFont();
   CreateBackground();
   CreateButton();
   if(ExportIndicators)
     {
      h_ema  = iMA(_Symbol, PERIOD_M15, 21, 0, MODE_EMA, PRICE_CLOSE);
      h_atr  = iATR(_Symbol, PERIOD_M15, 14);
      h_macd = iMACD(_Symbol, PERIOD_M15, 12, 26, 9, PRICE_CLOSE);
     }
   Render();
   return(INIT_SUCCEEDED);
  }

//+------------------------------------------------------------------+
void OnDeinit(const int reason)
  {
   EventKillTimer();
   ObjectsDeleteAll(0, PFX);
   if(h_ema != INVALID_HANDLE)  IndicatorRelease(h_ema);
   if(h_atr != INVALID_HANDLE)  IndicatorRelease(h_atr);
   if(h_macd != INVALID_HANDLE) IndicatorRelease(h_macd);
   ChartRedraw();
  }

//+------------------------------------------------------------------+
void OnTimer()
  {
   if(ExportIndicators && !g_exported)
      g_exported = ExportIndicatorValues();
   Render();
  }

//+------------------------------------------------------------------+
void OnChartEvent(const int id, const long &lparam, const double &dparam, const string &sparam)
  {
   if(id == CHARTEVENT_OBJECT_CLICK && sparam == PFX + "stop")
     {
      ObjectSetInteger(0, PFX + "stop", OBJPROP_STATE, false);
      int answer = MessageBox("Close ALL " + g_title + " positions and block new trades?\n\n"
                              "The Python service must be running to act on this.",
                              g_title + " STOP ALL", MB_YESNO | MB_ICONWARNING);
      if(answer == IDYES)
         WriteStopFlag();
     }
  }

//+------------------------------------------------------------------+
void WriteStopFlag()
  {
   int h = FileOpen(STOP_FILE, FILE_WRITE | FILE_TXT | FILE_ANSI | FILE_COMMON, '\t', CP_UTF8);
   if(h == INVALID_HANDLE)
     {
      Alert(g_title, ": could not write the stop flag, error ", GetLastError());
      return;
     }
   FileWriteString(h, "STOP ALL from MT5 panel at " + TimeToString(TimeGMT(), TIME_DATE | TIME_SECONDS) + " UTC\n");
   FileClose(h);
   Alert(g_title, ": STOP ALL requested. Watch Telegram or the dashboard for confirmation.");
  }

//+------------------------------------------------------------------+
//| Layout helpers                                                    |
//+------------------------------------------------------------------+
void MeasureFont()
  {
   uint w = 0, hgt = 0;
   if(TextSetFont("Consolas", -FontSize * 10) && TextGetSize("0000000000", w, hgt) && w > 0)
     {
      g_cw = (int)MathMax(5, MathRound(w / 10.0));
      g_rh = (int)hgt + 4;
     }
   else
     {
      g_cw = (int)MathMax(5, MathRound(FontSize * 0.8));
      g_rh = FontSize + 7;
     }
  }

void CreateBackground()
  {
   string n = PFX + "bg";
   ObjectCreate(0, n, OBJ_RECTANGLE_LABEL, 0, 0, 0);
   ObjectSetInteger(0, n, OBJPROP_CORNER, CORNER_LEFT_UPPER);
   ObjectSetInteger(0, n, OBJPROP_XDISTANCE, LEFT_X - 6);
   ObjectSetInteger(0, n, OBJPROP_YDISTANCE, TOP_Y - 4);
   ObjectSetInteger(0, n, OBJPROP_XSIZE, 100);
   ObjectSetInteger(0, n, OBJPROP_YSIZE, 20);
   ObjectSetInteger(0, n, OBJPROP_BGCOLOR, C'20,22,28');
   ObjectSetInteger(0, n, OBJPROP_BORDER_TYPE, BORDER_FLAT);
   ObjectSetInteger(0, n, OBJPROP_COLOR, C'70,70,80');
   ObjectSetInteger(0, n, OBJPROP_BACK, false);
   ObjectSetInteger(0, n, OBJPROP_SELECTABLE, false);
   ObjectSetInteger(0, n, OBJPROP_HIDDEN, true);
  }

void ResizeBackground(int rows)
  {
   string n = PFX + "bg";
   if(ObjectFind(0, n) < 0)
      CreateBackground();
   ObjectSetInteger(0, n, OBJPROP_XSIZE, g_maxch * g_cw + 12);
   ObjectSetInteger(0, n, OBJPROP_YSIZE, rows * g_rh + 8);
  }

void CreateButton()
  {
   string n = PFX + "stop";
   ObjectCreate(0, n, OBJ_BUTTON, 0, 0, 0);
   ObjectSetInteger(0, n, OBJPROP_CORNER, CORNER_RIGHT_UPPER);
   ObjectSetInteger(0, n, OBJPROP_XDISTANCE, 130);
   ObjectSetInteger(0, n, OBJPROP_YDISTANCE, 24);
   ObjectSetInteger(0, n, OBJPROP_XSIZE, 120);
   ObjectSetInteger(0, n, OBJPROP_YSIZE, 30);
   ObjectSetString(0, n, OBJPROP_TEXT, "STOP ALL");
   ObjectSetInteger(0, n, OBJPROP_BGCOLOR, clrFireBrick);
   ObjectSetInteger(0, n, OBJPROP_COLOR, clrWhite);
   ObjectSetInteger(0, n, OBJPROP_FONTSIZE, 10);
   ObjectSetInteger(0, n, OBJPROP_SELECTABLE, false);
  }

//| Draw one text segment on a row at character column `ch`.          |
//| `ch` moves past the text so segments can be chained.             |
void Seg(int row, int &ch, string text, color c)
  {
   if(StringLen(text) > MAX_SEG)
      text = StringSubstr(text, 0, MAX_SEG - 3) + "...";
   string n = ROW_PFX + IntegerToString(row) + "c" + IntegerToString(ch);
   if(ObjectFind(0, n) < 0)
     {
      ObjectCreate(0, n, OBJ_LABEL, 0, 0, 0);
      ObjectSetInteger(0, n, OBJPROP_CORNER, CORNER_LEFT_UPPER);
      ObjectSetString(0, n, OBJPROP_FONT, "Consolas");
      ObjectSetInteger(0, n, OBJPROP_SELECTABLE, false);
      ObjectSetInteger(0, n, OBJPROP_HIDDEN, true);
     }
   ObjectSetInteger(0, n, OBJPROP_XDISTANCE, LEFT_X + ch * g_cw);
   ObjectSetInteger(0, n, OBJPROP_YDISTANCE, TOP_Y + row * g_rh);
   ObjectSetInteger(0, n, OBJPROP_FONTSIZE, FontSize);
   ObjectSetInteger(0, n, OBJPROP_COLOR, c);
   ObjectSetString(0, n, OBJPROP_TEXT, text);
   if(g_nused >= ArraySize(g_used))
      ArrayResize(g_used, g_nused + 32);
   g_used[g_nused++] = n;
   ch += StringLen(text);
   if(ch > g_maxch)
      g_maxch = ch;
  }

//| Draw text at a fixed column (table cells).                        |
void Cell(int row, int col, string text, color c)
  {
   int ch = col;
   Seg(row, ch, text, c);
  }

//| "Label: value" with the value wrapped over at most `max_rows`.   |
void LabeledWrap(int &row, string label, string value, color lc, color vc, int max_rows)
  {
   int ch = 0;
   Seg(row, ch, label, lc);
   int indent = ch;
   string rest = value;
   for(int i = 0; i < max_rows && StringLen(rest) > 0; i++)
     {
      string piece = rest;
      if(StringLen(rest) > MAX_SEG && i < max_rows - 1)
        {
         int cut = MAX_SEG;
         for(int j = MAX_SEG; j > MAX_SEG / 2; j--)
            if(StringGetCharacter(rest, j) == ' ')
              { cut = j; break; }
         piece = StringSubstr(rest, 0, cut);
         rest = StringSubstr(rest, cut);
         StringTrimLeft(rest);
        }
      else
         rest = "";
      int c2 = indent;
      Seg(row, c2, piece, vc);
      row++;
     }
   if(StringLen(value) == 0)
      row++;
  }

//| Remove labels that were not drawn this render (closed positions,  |
//| fewer signals, offline state).                                    |
void RemoveStale()
  {
   for(int i = ObjectsTotal(0, 0, -1) - 1; i >= 0; i--)
     {
      string n = ObjectName(0, i, 0, -1);
      if(StringFind(n, ROW_PFX) != 0)
         continue;
      bool used = false;
      for(int k = 0; k < g_nused; k++)
         if(g_used[k] == n)
           { used = true; break; }
      if(!used)
         ObjectDelete(0, n);
     }
  }

//+------------------------------------------------------------------+
//| Status file parsing and formatting                                |
//+------------------------------------------------------------------+
string Kv(string key)
  {
   for(int i = 0; i < g_nk; i++)
      if(g_keys[i] == key)
         return (StringLen(g_vals[i]) > 0 ? g_vals[i] : "-");
   return "-";
  }

bool HasKv(string key)
  {
   for(int i = 0; i < g_nk; i++)
      if(g_keys[i] == key && StringLen(g_vals[i]) > 0)
         return true;
   return false;
  }

bool IsNumber(string s)
  {
   StringTrimLeft(s);
   StringTrimRight(s);
   int n = StringLen(s);
   if(n == 0)
      return false;
   int digits = 0;
   for(int i = 0; i < n; i++)
     {
      ushort ch = StringGetCharacter(s, i);
      if(ch >= '0' && ch <= '9')
         digits++;
      else if(!(ch == '.' || ch == ',' || ((ch == '-' || ch == '+') && i == 0)))
         return false;
     }
   return digits > 0;
  }

double ToNumber(string s)
  {
   StringReplace(s, ",", "");
   StringTrimLeft(s);
   StringTrimRight(s);
   return StringToDouble(s);
  }

//| "1.85% of 3% cap" -> "1.85% / 3.00%", "2 of 5" -> "2 / 5".        |
//| `used` returns used/limit (or -1 if it cannot be parsed).        |
//| Values in any other format are shown as they are.                |
string Ratio(string raw, bool pct, double &used)
  {
   used = -1;
   if(raw == "-" || StringLen(raw) == 0)
      return "-";
   string parts[];
   string tmp = raw;
   StringReplace(tmp, " of ", "|");
   if(StringSplit(tmp, '|', parts) != 2)
      return raw;
   string a = parts[0], b = parts[1];
   StringReplace(a, "%", "");
   StringReplace(b, "%", "");
   StringReplace(b, "cap", "");
   if(!IsNumber(a) || !IsNumber(b))
      return raw;
   double x = ToNumber(a), y = ToNumber(b);
   if(y > 0)
      used = x / y;
   if(pct)
      return StringFormat("%.2f%% / %.2f%%", x, y);
   return StringFormat("%s / %s", DoubleToString(x, 0), DoubleToString(y, 0));
  }

color UsageColor(double used)
  {
   if(used < 0)
      return clrSilver;
   if(used >= 1.0)
      return clrOrangeRed;
   if(used >= 0.8)
      return clrOrange;
   return clrWhite;
  }

int SymbolDigits(string sym)
  {
   long d = 0;
   if(sym == _Symbol)
      return _Digits;
   if(SymbolInfoInteger(sym, SYMBOL_DIGITS, d) && d > 0)
      return (int)d;
   return 2;  // gold quotes in 2 digits on most brokers
  }

string Price(string raw, int digits)
  {
   if(!IsNumber(raw))
      return "-";
   double v = ToNumber(raw);
   if(v == 0.0)
      return "-";  // no SL / TP set
   return DoubleToString(v, digits);
  }

void PushPos(string &parts[])
  {
   if(g_np >= ArraySize(p_ticket))
     {
      int sz = g_np + 8;
      ArrayResize(p_ticket, sz); ArrayResize(p_symbol, sz); ArrayResize(p_side, sz); ArrayResize(p_vol, sz);
      ArrayResize(p_open, sz); ArrayResize(p_sl, sz); ArrayResize(p_tp, sz); ArrayResize(p_pl, sz);
     }
   p_ticket[g_np] = parts[1]; p_symbol[g_np] = parts[2]; p_side[g_np] = parts[3]; p_vol[g_np] = parts[4];
   p_open[g_np] = parts[5]; p_sl[g_np] = parts[6]; p_tp[g_np] = parts[7]; p_pl[g_np] = parts[8];
   g_np++;
  }

void PushSig(string &parts[])
  {
   if(g_ns >= ArraySize(s_symbol))
     {
      int sz = g_ns + 8;
      ArrayResize(s_symbol, sz); ArrayResize(s_time, sz); ArrayResize(s_outcome, sz); ArrayResize(s_reason, sz);
     }
   s_symbol[g_ns] = parts[1]; s_time[g_ns] = parts[2]; s_outcome[g_ns] = parts[3]; s_reason[g_ns] = parts[4];
   g_ns++;
  }

bool ReadStatus()
  {
   g_nk = 0; g_np = 0; g_ns = 0;
   int h = FileOpen(STATUS_FILE, FILE_READ | FILE_TXT | FILE_ANSI | FILE_COMMON | FILE_SHARE_READ | FILE_SHARE_WRITE,
                    '\t', CP_UTF8);
   if(h == INVALID_HANDLE)
      return false;
   while(!FileIsEnding(h))
     {
      string line = FileReadString(h);
      StringTrimRight(line);
      string parts[];
      int k = StringSplit(line, '|', parts);
      if(k >= 3 && parts[0] == "KV")
        {
         if(g_nk >= ArraySize(g_keys))
           {
            ArrayResize(g_keys, g_nk + 32);
            ArrayResize(g_vals, g_nk + 32);
           }
         g_keys[g_nk] = parts[1];
         g_vals[g_nk] = parts[2];
         g_nk++;
        }
      else if(k >= 9 && parts[0] == "POS")
         PushPos(parts);
      else if(k >= 5 && parts[0] == "SIG")
         PushSig(parts);
      // any other line type is ignored
     }
   FileClose(h);
   return true;
  }

//+------------------------------------------------------------------+
//| Render                                                            |
//+------------------------------------------------------------------+
void Render()
  {
   g_nused = 0;
   g_maxch = 0;
   int row = 0, ch = 0;

   if(!ReadStatus())
     {
      g_title = DEFAULT_NAME;
      Seg(row, ch, g_title + ": BOT OFFLINE (no status file yet)", clrRed);
      row++;
      Finish(row);
      return;
     }

   g_title = HasKv("display_name") ? Kv("display_name") : DEFAULT_NAME;
   datetime updated = 0;
   if(HasKv("updated_utc"))
      updated = StringToTime(Kv("updated_utc"));
   long age = (long)(TimeGMT() - updated);
   bool offline = (updated == 0 || age > StaleSeconds);

   // row: title and run state
   string kill = Kv("kill_switch"), paused = Kv("paused"), acct = Kv("account");
   ch = 0;
   Seg(row, ch, g_title + "  ", clrGold);
   if(offline)
     {
      if(updated == 0)
         Seg(row, ch, "BOT OFFLINE (no update time in status)", clrRed);
      else
         Seg(row, ch, "BOT OFFLINE (last update " + IntegerToString(age) + " s ago)", clrRed);
      row++;
      ch = 0;
      Seg(row, ch, "Last known values:", clrGray);
     }
   else
     {
      Seg(row, ch, "mode " + Kv("mode") + " | ", clrLime);
      Seg(row, ch, acct, acct == "DEMO" ? clrLime : (acct == "LIVE" ? clrOrangeRed : clrSilver));
      Seg(row, ch, " | kill switch ", clrLime);
      Seg(row, ch, kill, kill == "ON" ? clrOrangeRed : clrLime);
      Seg(row, ch, " | paused ", clrLime);
      Seg(row, ch, paused, paused == "yes" ? clrOrange : clrLime);
     }
   row++;

   // row: equity and today's P/L
   string pnl = Kv("today_pnl");
   color pnl_c = StringGetCharacter(pnl, 0) == '-' ? clrTomato : (StringGetCharacter(pnl, 0) == '+' ? clrLime : clrWhite);
   ch = 0;
   Seg(row, ch, "Equity " + Kv("equity") + "   Today ", clrWhite);
   Seg(row, ch, pnl, pnl_c);
   Seg(row, ch, "   Approvals " + Kv("approvals"), clrWhite);
   row++;

   // row: open risk vs cap, positions vs max
   double u = -1;
   ch = 0;
   string risk = Ratio(Kv("open_risk"), true, u);
   Seg(row, ch, "Open risk ", clrWhite);
   Seg(row, ch, risk, UsageColor(u));
   string posmax = Ratio(Kv("positions_max"), false, u);
   if(posmax == "-" && HasKv("positions"))
      posmax = Kv("positions") + " / -";  // older status files: count only
   Seg(row, ch, "   Positions ", clrWhite);
   Seg(row, ch, posmax, UsageColor(u));
   row++;

   // row: trades today, daily loss, drawdown (each vs its limit)
   ch = 0;
   Seg(row, ch, "Trades today ", clrWhite);
   string tt = Ratio(Kv("trades_today"), false, u);
   Seg(row, ch, tt, UsageColor(u));
   Seg(row, ch, "   Daily loss ", clrWhite);
   string dl = Ratio(Kv("daily_loss"), true, u);
   Seg(row, ch, dl, UsageColor(u));
   row++;
   ch = 0;
   Seg(row, ch, "Drawdown ", clrWhite);
   string dd = Ratio(Kv("drawdown"), true, u);
   Seg(row, ch, dd, UsageColor(u));
   row++;

   // news and sentiment (values wrap onto a second row when long)
   LabeledWrap(row, "Next news: ", Kv("next_news"), clrGold, clrGold, 2);
   LabeledWrap(row, "Sentiment: ", Kv("sentiment"), clrSilver, clrSilver, 2);

   // positions table
   ch = 0;
   Seg(row, ch, "Open positions (" + IntegerToString(g_np) + "):", clrDeepSkyBlue);
   row++;
   if(g_np == 0)
     {
      ch = 0;
      Seg(row, ch, "  none", clrSilver);
      row++;
     }
   else
     {
      // column offsets in characters
      int cT = 2, cS = 14, cL = 20, cO = 27, cSL = 38, cTP = 49, cP = 60;
      Cell(row, cT, "Ticket", clrGray);
      Cell(row, cS, "Side", clrGray);
      Cell(row, cL, "Lots", clrGray);
      Cell(row, cO, "Open", clrGray);
      Cell(row, cSL, "SL", clrGray);
      Cell(row, cTP, "TP", clrGray);
      Cell(row, cP, "P/L", clrGray);
      row++;
      int shown = MathMin(g_np, MathMax(1, MaxPositionRows));
      for(int i = 0; i < shown; i++)
        {
         int dg = SymbolDigits(p_symbol[i]);
         string side = p_side[i];
         string pl = p_pl[i];
         double plv = IsNumber(pl) ? ToNumber(pl) : 0.0;
         string vol = IsNumber(p_vol[i]) ? DoubleToString(ToNumber(p_vol[i]), 2) : p_vol[i];
         Cell(row, cT, "#" + p_ticket[i], clrWhite);
         Cell(row, cS, side, side == "BUY" ? clrDodgerBlue : (side == "SELL" ? clrTomato : clrWhite));
         Cell(row, cL, vol, clrWhite);
         Cell(row, cO, Price(p_open[i], dg), clrWhite);
         Cell(row, cSL, Price(p_sl[i], dg), clrSilver);
         Cell(row, cTP, Price(p_tp[i], dg), clrSilver);
         Cell(row, cP, IsNumber(pl) ? StringFormat("%+.2f", plv) : pl, plv < 0 ? clrTomato : (plv > 0 ? clrLime : clrWhite));
         row++;
        }
      if(g_np > shown)
        {
         ch = 0;
         Seg(row, ch, "  +" + IntegerToString(g_np - shown) + " more", clrSilver);
         row++;
        }
     }

   // last signals
   ch = 0;
   Seg(row, ch, "Last signal:", clrDeepSkyBlue);
   row++;
   if(g_ns == 0)
     {
      ch = 0;
      Seg(row, ch, "  none yet", clrSilver);
      row++;
     }
   int sshown = MathMin(g_ns, MathMax(1, MaxSignalRows));
   for(int i = 0; i < sshown; i++)
     {
      ch = 0;
      Seg(row, ch, "  " + s_symbol[i] + " " + s_time[i] + "  ", clrSilver);
      Seg(row, ch, s_outcome[i] + ": ", s_outcome[i] == "traded" ? clrLime : clrSilver);
      Seg(row, ch, s_reason[i], clrSilver);
      row++;
     }
   Finish(row);
  }

void Finish(int rows)
  {
   RemoveStale();
   ResizeBackground(rows);
   ChartRedraw();
  }

//+------------------------------------------------------------------+
bool ExportIndicatorValues()
  {
   if(BarsCalculated(h_ema) < ExportBars || BarsCalculated(h_atr) < ExportBars || BarsCalculated(h_macd) < ExportBars)
      return false;  // not ready yet, try again on the next timer tick
   double ema[], atr[], macd[], sigl[], cls[];
   datetime tm[];
   int n = ExportBars;
   if(CopyBuffer(h_ema, 0, 1, n, ema) != n || CopyBuffer(h_atr, 0, 1, n, atr) != n ||
      CopyBuffer(h_macd, 0, 1, n, macd) != n || CopyBuffer(h_macd, 1, 1, n, sigl) != n ||
      CopyClose(_Symbol, PERIOD_M15, 1, n, cls) != n || CopyTime(_Symbol, PERIOD_M15, 1, n, tm) != n)
      return false;
   string name = "fxbot\\ind_" + _Symbol + "_M15.csv";
   int h = FileOpen(name, FILE_WRITE | FILE_TXT | FILE_ANSI | FILE_COMMON, '\t', CP_UTF8);
   if(h == INVALID_HANDLE)
      return false;
   FileWriteString(h, "time,close,ema21,atr14,macd,macd_signal\n");
   for(int i = 0; i < n; i++)
      FileWriteString(h, StringFormat("%I64d,%.8f,%.8f,%.8f,%.8f,%.8f\n", (long)tm[i], cls[i], ema[i], atr[i], macd[i],
                                      sigl[i]));
   FileClose(h);
   Print("fxbot: exported ", n, " M15 indicator values to Common\\Files\\", name);
   return true;
  }
//+------------------------------------------------------------------+
