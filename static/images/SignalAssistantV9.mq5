#property version "9.00"
#include <Trade/Trade.mqh>

input double RiskPercent=1.0;  // Risk per trade (%)
input double SL_ATR=1.5;       // Stop loss (x ATR)
input double TP_ATR=3.0;       // Take profit (x ATR)
input double MinADX=20;        // Minimum ADX
input int    NewsMinutes=60;   // News block (minutes)
input double MaxSpread=15;     // Max spread (% of ATR)
input double MaxDailyLoss=3.0; // Stop new trades after daily loss (%)
input bool   AutoBreakEven=false; // Auto break even
input bool   AllowReal=false;  // Allow buttons on a REAL account
input int    MinSupport=4;     // Supports needed (0-8)
input bool   PopupAlert=true;  // Alert on new signal

#define MAGIC 550055
CTrade trade;
ENUM_TIMEFRAMES TF[6]={PERIOD_M5,PERIOD_M15,PERIOD_M30,PERIOD_H1,PERIOD_H4,PERIOD_D1};
string TFN[6]={"M5","M15","M30","H1","H4","D1"};
int hTF[6],hFast,hSlow,hRSI,hMACD,hADX,hATR,X=10,Y=22,tfDir[6],score;
bool onRight=true,hidden=false,details=false,help=false,pass[5];
double risk,rsiV,adxV;
bool showWhy=true,moved=false,dragging=false,wasDown=false,pro=false;
int lastX,lastY,hBB,hSto,hIchi,supN=0;
bool supPage=false,statsPage=false,sup[8];
string supName[8]={"VWAP side","Bollinger","Stochastic","Ichimoku cloud","Break/sweep","Value gap","London/NY","Weekly open"};
int side=0,agreeN=0;
string P="SA3_",action="WAIT",why="Loading",names[5],news[2],note="",last="";
double entry,sl,tp,lots,atr,spread;

int OnInit()
{
   hFast=iMA(_Symbol,_Period,50,0,MODE_EMA,PRICE_CLOSE);
   hSlow=iMA(_Symbol,_Period,200,0,MODE_EMA,PRICE_CLOSE);
   hRSI=iRSI(_Symbol,_Period,14,PRICE_CLOSE);
   hMACD=iMACD(_Symbol,_Period,12,26,9,PRICE_CLOSE);
   hADX=iADX(_Symbol,_Period,14);
   hATR=iATR(_Symbol,_Period,14);
   for(int i=0;i<6;i++) hTF[i]=iMA(_Symbol,TF[i],50,0,MODE_EMA,PRICE_CLOSE);
   risk=MathMax(0.25,MathMin(2.0,RiskPercent));
   ChartSetInteger(0,CHART_COLOR_BACKGROUND,clrBlack);
   ChartSetInteger(0,CHART_COLOR_FOREGROUND,clrSilver);
   ChartSetInteger(0,CHART_COLOR_GRID,C'25,25,25');
   ChartSetInteger(0,CHART_COLOR_CANDLE_BULL,C'0,220,130');
   ChartSetInteger(0,CHART_COLOR_CHART_UP,C'0,220,130');
   ChartSetInteger(0,CHART_COLOR_CANDLE_BEAR,C'255,60,90');
   ChartSetInteger(0,CHART_COLOR_CHART_DOWN,C'255,60,90');
   hBB=iBands(_Symbol,_Period,20,0,2.0,PRICE_CLOSE);
   hSto=iStochastic(_Symbol,_Period,5,3,3,MODE_SMA,STO_LOWHIGH);
   hIchi=iIchimoku(_Symbol,_Period,9,26,52);
   ChartSetInteger(0,CHART_EVENT_MOUSE_MOVE,true);
   trade.SetExpertMagicNumber(MAGIC);
   trade.SetTypeFillingBySymbol(_Symbol);
   ChartSetInteger(0,CHART_SHOW_ONE_CLICK,false);
   ChartSetInteger(0,CHART_FOREGROUND,false);
   EventSetTimer(3);
   OnTimer();
   return INIT_SUCCEEDED;
}
void OnDeinit(const int r){ EventKillTimer(); ObjectsDeleteAll(0,P); ChartSetInteger(0,CHART_MOUSE_SCROLL,true); }

void Obj(string n,ENUM_OBJECT type,int x,int y)
{
   if(ObjectFind(0,P+n)<0) ObjectCreate(0,P+n,type,0,0,0);
   ObjectSetInteger(0,P+n,OBJPROP_XDISTANCE,X+x);
   ObjectSetInteger(0,P+n,OBJPROP_YDISTANCE,Y+y);
}
void Box(string n,int x,int y,int w,int h,color c)
{
   Obj(n,OBJ_RECTANGLE_LABEL,x,y);
   ObjectSetInteger(0,P+n,OBJPROP_XSIZE,w);
   ObjectSetInteger(0,P+n,OBJPROP_YSIZE,h);
   ObjectSetInteger(0,P+n,OBJPROP_BGCOLOR,c);
   ObjectSetInteger(0,P+n,OBJPROP_BORDER_TYPE,BORDER_FLAT);
}
void Text(string n,int x,int y,string s,color c=clrWhite,int size=10)
{
   Obj(n,OBJ_LABEL,x,y);
   ObjectSetString(0,P+n,OBJPROP_FONT,"Consolas");
   ObjectSetString(0,P+n,OBJPROP_TEXT,s=="" ? " " : s);
   ObjectSetInteger(0,P+n,OBJPROP_COLOR,c);
   ObjectSetInteger(0,P+n,OBJPROP_FONTSIZE,size);
}
void Button(string n,int x,int y,int w,int h,string s,color c)
{
   Obj(n,OBJ_BUTTON,x,y);
   ObjectSetInteger(0,P+n,OBJPROP_XSIZE,w);
   ObjectSetInteger(0,P+n,OBJPROP_YSIZE,h);
   ObjectSetString(0,P+n,OBJPROP_TEXT,s);
   ObjectSetInteger(0,P+n,OBJPROP_BGCOLOR,C'14,14,14');
   ObjectSetInteger(0,P+n,OBJPROP_COLOR,c);
   ObjectSetInteger(0,P+n,OBJPROP_BORDER_COLOR,c);
   ObjectSetInteger(0,P+n,OBJPROP_ZORDER,10);
}
void Level(string n,double price,color c)
{
   if(price<=0){ ObjectDelete(0,P+n); return; }
   if(ObjectFind(0,P+n)<0) ObjectCreate(0,P+n,OBJ_HLINE,0,0,price);
   ObjectSetDouble(0,P+n,OBJPROP_PRICE,price);
   ObjectSetInteger(0,P+n,OBJPROP_COLOR,c);
   ObjectSetInteger(0,P+n,OBJPROP_STYLE,STYLE_DASH);
}
bool Get(int h,int b,double &v)
{
   double a[1];
   if(CopyBuffer(h,b,1,1,a)!=1) return false;
   v=a[0]; return true;
}
bool News(bool &blocked)
{
   blocked=false;
   news[0]="No high-impact news found"; news[1]="";
   datetime now=TimeTradeServer(),first=0,second=0;
   string cur[2];
   cur[0]=SymbolInfoString(_Symbol,SYMBOL_CURRENCY_BASE);
   cur[1]=SymbolInfoString(_Symbol,SYMBOL_CURRENCY_PROFIT);
   for(int c=0;c<2;c++)
   {
      MqlCalendarValue v[];
      ResetLastError();
      CalendarValueHistory(v,now-NewsMinutes*60,now+3*86400,NULL,cur[c]);
      if(GetLastError()!=0) return false;
      for(int i=0;i<ArraySize(v);i++)
      {
         MqlCalendarEvent e;
         if(!CalendarEventById(v[i].event_id,e)) return false;
         if(e.importance!=CALENDAR_IMPORTANCE_HIGH) continue;
         datetime w=v[i].time;
         if(MathAbs((long)(w-now))<=NewsMinutes*60) blocked=true;
         if(w<now) continue;
         long m=(long)(w-now)/60;
         string s=cur[c]+" in "+(string)(m/60)+"h "+(string)(m%60)+"m  "+StringSubstr(e.name,0,35);
         if(first==0 || w<first){ second=first; news[1]=first==0 ? "" : news[0]; first=w; news[0]=s; }
         else if(second==0 || w<second){ second=w; news[1]=s; }
      }
   }
   return true;
}
double Today()
{
   double sum=AccountInfoDouble(ACCOUNT_PROFIT);
   HistorySelect(iTime(_Symbol,PERIOD_D1,0),TimeCurrent()+60);
   for(int i=HistoryDealsTotal()-1;i>=0;i--)
   {
      ulong d=HistoryDealGetTicket(i);
      long type=HistoryDealGetInteger(d,DEAL_TYPE);
      if(type==DEAL_TYPE_BUY || type==DEAL_TYPE_SELL)
         sum+=HistoryDealGetDouble(d,DEAL_PROFIT)+HistoryDealGetDouble(d,DEAL_SWAP)+HistoryDealGetDouble(d,DEAL_COMMISSION);
   }
   return sum;
}
// Eight confirmations from the notes, checked in the signal direction
void Support(int dir)
{
   ArrayInitialize(sup,false);
   double c=iClose(_Symbol,_Period,1),mid,up,low,k,a,b;
   MqlRates r[];
   int n=CopyRates(_Symbol,PERIOD_M5,iTime(_Symbol,PERIOD_D1,0),TimeCurrent(),r);
   double pv=0,vol=0;
   for(int i=0;i<n;i++){ pv+=(r[i].high+r[i].low+r[i].close)/3*r[i].tick_volume; vol+=(double)r[i].tick_volume; }
   sup[0]=vol>0&&(c-pv/vol)*dir>0;
   if(Get(hBB,0,mid)&&Get(hBB,1,up)&&Get(hBB,2,low)) sup[1]=(c-mid)*dir>0&&c<=up&&c>=low;
   if(Get(hSto,0,k)) sup[2]=dir>0 ? k<80 : k>20;
   if(Get(hIchi,2,a)&&Get(hIchi,3,b)) sup[3]=dir>0 ? c>MathMax(a,b) : c<MathMin(a,b);
   int h=iHighest(_Symbol,_Period,MODE_HIGH,20,2),l=iLowest(_Symbol,_Period,MODE_LOW,20,2);
   if(h>=0&&l>=0)
   {
      double hi=iHigh(_Symbol,_Period,h),lo=iLow(_Symbol,_Period,l);
      sup[4]=dir>0 ? c>hi||(iLow(_Symbol,_Period,1)<lo&&c>lo) : c<lo||(iHigh(_Symbol,_Period,1)>hi&&c<hi);
   }
   for(int i=1;i<=10;i++)
      if(dir>0 ? iLow(_Symbol,_Period,i)>iHigh(_Symbol,_Period,i+2) : iHigh(_Symbol,_Period,i)<iLow(_Symbol,_Period,i+2)) sup[5]=true;
   MqlDateTime g;
   TimeToStruct(TimeGMT(),g);
   sup[6]=g.hour>=7&&g.hour<21;
   double wo=iOpen(_Symbol,PERIOD_W1,0);
   sup[7]=wo>0&&(c-wo)*dir>0;
   supN=0;
   for(int i=0;i<8;i++) if(sup[i]) supN++;
}
void SupportView()
{
   for(int i=0;i<8;i++)
      Text(i<5 ? "c"+(string)i : i==5 ? "e" : i==6 ? "s" : "p",i<5 ? 12 : 260,66+(i<5 ? i : i-5)*18,
           (sup[i] ? "YES  " : "no   ")+supName[i],sup[i] ? clrLime : clrSilver);
   Text("l",260,120,"Support "+(string)supN+" of 8",clrGold);
   Text("r",260,138,"Need "+(string)MinSupport,clrSilver);
}
void Analyze()
{
   action="WAIT"; side=0; entry=0; sl=0; tp=0; lots=0;
   double fast,slow,rsi,macd,sig,adx,close=iClose(_Symbol,_Period,1);
   MqlTick t;
   if(!Get(hFast,0,fast)||!Get(hSlow,0,slow)||!Get(hRSI,0,rsi)||!Get(hMACD,0,macd)||
      !Get(hMACD,1,sig)||!Get(hADX,0,adx)||!Get(hATR,0,atr)||atr<=0||close<=0||!SymbolInfoTick(_Symbol,t))
   { why="Loading data"; return; }
   int dir=close>slow ? 1 : -1, agree=0;
   for(int i=0;i<6;i++)
   {
      double ma,px=iClose(_Symbol,TF[i],1);
      tfDir[i]=(Get(hTF[i],0,ma)&&px>0) ? (px>ma ? 1 : -1) : 0;
      if(tfDir[i]==dir) agree++;
   }
   pass[0]=(fast-slow)*dir>0;                       names[0]="Trend EMA 50/200";
   pass[1]=dir>0 ? rsi>50&&rsi<70 : rsi<50&&rsi>30; names[1]="RSI "+DoubleToString(rsi,1);
   pass[2]=(macd-sig)*dir>0;                        names[2]="MACD momentum";
   pass[3]=adx>=MinADX;                             names[3]="ADX "+DoubleToString(adx,1);
   pass[4]=agree>=4;                                names[4]="Timeframes "+(string)agree+"/6";
   side=dir; rsiV=rsi; adxV=adx; agreeN=agree;
   Support(dir);
   score=0;
   for(int i=0;i<5;i++) if(pass[i]) score++;
   bool blocked;
   bool ok=News(blocked);
   spread=(t.ask-t.bid)/atr*100;
   if(!ok){ why="News unavailable"; news[0]="Calendar not available"; return; }
   if(blocked){ why="High-impact news is close"; return; }
   if(spread>MaxSpread){ why="Spread too high"; return; }
   if(score<5){ why=(string)score+" of 5 checks agree"; return; }
   if(supN<MinSupport){ why="Only "+(string)supN+" of 8 supports"; return; }
   action=dir>0 ? "BUY" : "SELL";
   why="All 5 checks agree";
   double tick=SymbolInfoDouble(_Symbol,SYMBOL_TRADE_TICK_SIZE),step=SymbolInfoDouble(_Symbol,SYMBOL_VOLUME_STEP),loss=0;
   entry=dir>0 ? t.ask : t.bid;
   sl=NormalizeDouble(MathRound((entry-dir*atr*SL_ATR)/tick)*tick,_Digits);
   tp=NormalizeDouble(MathRound((entry+dir*atr*TP_ATR)/tick)*tick,_Digits);
   if(OrderCalcProfit(dir>0 ? ORDER_TYPE_BUY : ORDER_TYPE_SELL,_Symbol,1.0,entry,sl,loss)&&loss<0&&step>0)
      lots=MathMin(SymbolInfoDouble(_Symbol,SYMBOL_VOLUME_MAX),
           NormalizeDouble(MathFloor(AccountInfoDouble(ACCOUNT_BALANCE)*risk/100/-loss/step)*step,8));
   if(lots<SymbolInfoDouble(_Symbol,SYMBOL_VOLUME_MIN)) lots=0;
}
// Plain instruction for the person
string Advice()
{
   for(int i=PositionsTotal()-1;i>=0;i--)
   {
      if(PositionGetTicket(i)==0||PositionGetString(POSITION_SYMBOL)!=_Symbol||PositionGetInteger(POSITION_MAGIC)!=MAGIC) continue;
      int d=PositionGetInteger(POSITION_TYPE)==POSITION_TYPE_BUY ? 1 : -1;
      double open=PositionGetDouble(POSITION_PRICE_OPEN),stop=PositionGetDouble(POSITION_SL);
      if(stop>0&&(stop-open)*d>=0) return "DO: hold, stop is at entry or better";
      if(atr>0&&(PositionGetDouble(POSITION_PRICE_CURRENT)-open)*d>=atr*SL_ATR) return "DO: press BREAK EVEN";
      return "DO: hold, do not widen your stop";
   }
   if(action=="WAIT") return "DO: wait. "+why;
   if(lots<=0) return "DO: skip, risk is too big for account";
   return "DO: check chart, then PLACE "+action;
}
void Details()
{
   double adx=0,a[];
   Get(hADX,0,adx);
   int n=CopyBuffer(hATR,0,1,50,a);
   double avg=0;
   for(int i=0;i<n;i++) avg+=a[i]/n;
   int hi=iHighest(_Symbol,_Period,MODE_HIGH,50,1),lo=iLowest(_Symbol,_Period,MODE_LOW,50,1);
   Text("c0",12,66,"Market: "+(adx>=35 ? "strong trend" : adx>=MinADX ? "trending" : "sideways"));
   Text("c1",12,84,"Volatility: "+(avg<=0 ? "..." : atr>avg*1.3 ? "HIGH, be careful" : atr<avg*0.7 ? "low" : "normal"));
   Text("c2",12,102,"Resistance (50 candles): "+(hi<0 ? "..." : DoubleToString(iHigh(_Symbol,_Period,hi),_Digits)),clrTomato);
   Text("c3",12,120,"Support (50 candles):    "+(lo<0 ? "..." : DoubleToString(iLow(_Symbol,_Period,lo),_Digits)),clrLime);
   Text("c4",12,138,"Yesterday: high "+DoubleToString(iHigh(_Symbol,PERIOD_D1,1),_Digits)+"  low "+DoubleToString(iLow(_Symbol,PERIOD_D1,1),_Digits),clrSilver);
   string clear[5]={"e","s","p","l","r"};
   for(int i=0;i<5;i++) Text(clear[i],260,66+i*18,"");
}
void Tip(string n,string s){ ObjectSetString(0,P+n,OBJPROP_TOOLTIP,s); }
void Help()
{
   string h[5]={"PLACE: opens the trade after you confirm",
                "BREAK EVEN: stop to entry when in profit",
                "CLOSE: closes this tool's trade here",
                "RISK - +: % you aim to lose at the stop",
                "ANALYSIS: trend, support, resistance"};
   for(int i=0;i<5;i++) Text("c"+(string)i,12,66+i*18,h[i],clrWhite);
   string clear[5]={"e","s","p","l","r"};
   for(int i=0;i<5;i++) Text(clear[i],260,66+i*18,"");
}
// Plain-language reason for the current call
string Reason()
{
   if(side==0) return "No analysis yet: "+why+".";
   string way=side>0 ? "up" : "down", t="";
   if(action=="WAIT")
   {
      t="WAIT because: "+why+". The market leans "+way+".";
      for(int i=0;i<5;i++) if(!pass[i]) t+=" Not confirmed: "+names[i]+".";
   }
   else t=action+" because price is "+(side>0 ? "above" : "below")+" the 200 average and the 50 average agrees."+
          " MACD momentum points "+way+".";
   t+=" RSI is "+DoubleToString(rsiV,0)+(rsiV<35 ? ", near oversold, so a bounce is possible." : rsiV>65 ? ", near overbought, so a pullback is possible." : ".");
   t+=" ADX "+DoubleToString(adxV,0)+(adxV>=35 ? " shows a strong trend." : adxV>=MinADX ? " shows a trend." : " shows a weak trend.");
   t+=" "+(string)agreeN+" of 6 timeframes point "+way+".";
   t+=" Extra support "+(string)supN+" of 8.";
   string against="";
   for(int i=0;i<8;i++) if(!sup[i]) against+=(against=="" ? " Missing: " : ", ")+supName[i];
   if(against!="") t+=against+".";
   int k=side>0 ? iHighest(_Symbol,_Period,MODE_HIGH,50,1) : iLowest(_Symbol,_Period,MODE_LOW,50,1);
   if(k>=0) t+=" Watch "+(side>0 ? "resistance " : "support ")+DoubleToString(side>0 ? iHigh(_Symbol,_Period,k) : iLow(_Symbol,_Period,k),_Digits)+": price may turn there.";
   if(action!="WAIT") t+=" The idea fails if price hits the stop at "+DoubleToString(sl,_Digits)+".";
   return t;
}
void Paragraph()
{
   int x=X>=370 ? -368 : 508, row=0;
   Box("wbg",x,0,360,296,clrBlack);
   Text("wh",x+12,8,"WHY",C'0,200,255',12);
   string words[],line="";
   int n=StringSplit(Reason(),' ',words);
   for(int i=0;i<=n;i++)
   {
      if(i==n || StringLen(line)+StringLen(words[i])>46)
      {
         if(row<17) Text("w"+(string)row,x+12,30+row*15,line,clrWhite,9);
         row++; line="";
      }
      if(i<n) line+=words[i]+" ";
   }
   for(;row<17;row++) Text("w"+(string)row,x+12,30+row*15,"");
}
// Extra readings: information only, not part of the signal
void Pro()
{
   MqlRates r[];
   int n=CopyRates(_Symbol,PERIOD_M5,iTime(_Symbol,PERIOD_D1,0),TimeCurrent(),r);
   double pv=0,vol=0,up=0,low=0,k=0,c=iClose(_Symbol,_Period,1);
   for(int i=0;i<n;i++){ pv+=(r[i].high+r[i].low+r[i].close)/3*r[i].tick_volume; vol+=(double)r[i].tick_volume; }
   bool bb=Get(hBB,1,up)&&Get(hBB,2,low), st=Get(hSto,0,k);
   int h=iHighest(_Symbol,_Period,MODE_HIGH,20,2), l=iLowest(_Symbol,_Period,MODE_LOW,20,2);
   string sweep="none";
   if(h>=0&&iHigh(_Symbol,_Period,1)>iHigh(_Symbol,_Period,h)&&c<iHigh(_Symbol,_Period,h)) sweep="highs taken, closed back below";
   if(l>=0&&iLow(_Symbol,_Period,1)<iLow(_Symbol,_Period,l)&&c>iLow(_Symbol,_Period,l)) sweep="lows taken, closed back above";
   string gap=iLow(_Symbol,_Period,1)>iHigh(_Symbol,_Period,3) ? "bullish" : iHigh(_Symbol,_Period,1)<iLow(_Symbol,_Period,3) ? "bearish" : "none";
   Text("c0",12,66,"Day VWAP: "+(vol>0 ? DoubleToString(pv/vol,_Digits)+(c>pv/vol ? ", price above" : ", price below") : "..."));
   Text("c1",12,84,"Bollinger: "+(!bb ? "..." : c>up ? "above upper band" : c<low ? "below lower band" : "inside bands"));
   Text("c2",12,102,"Stochastic: "+(!st ? "..." : DoubleToString(k,0)+(k>80 ? " overbought" : k<20 ? " oversold" : " neutral")));
   Text("c3",12,120,"Liquidity sweep: "+sweep);
   Text("c4",12,138,"Fair value gap: "+gap);
}
// Results of closed trades opened with this tool (all symbols)
void Stats()
{
   ulong ids[]; double pl[]; int n=0;
   HistorySelect(0,TimeCurrent()+60);
   for(int i=0;i<HistoryDealsTotal();i++)
   {
      ulong d=HistoryDealGetTicket(i);
      ulong pos=(ulong)HistoryDealGetInteger(d,DEAL_POSITION_ID);
      int k=0;
      while(k<n&&ids[k]!=pos) k++;
      if(k==n)
      {
         if(HistoryDealGetInteger(d,DEAL_MAGIC)!=MAGIC) continue;
         ArrayResize(ids,n+1); ArrayResize(pl,n+1); ids[n]=pos; pl[n]=0; n++;
      }
      pl[k]+=HistoryDealGetDouble(d,DEAL_PROFIT)+HistoryDealGetDouble(d,DEAL_SWAP)+HistoryDealGetDouble(d,DEAL_COMMISSION);
   }
   int total=0,wins=0; double won=0,lost=0;
   for(int i=0;i<n;i++)
   {
      if(PositionSelectByTicket(ids[i])) continue;
      total++;
      if(pl[i]>0){ wins++; won+=pl[i]; } else lost-=pl[i];
   }
   Text("c0",12,66,"Closed trades: "+(string)total);
   Text("c1",12,84,"Win rate: "+(total>0 ? DoubleToString(100.0*wins/total,0)+"%" : "-"));
   Text("c2",12,102,"Net result: "+DoubleToString(won-lost,2),won>=lost ? clrLime : clrTomato);
   Text("c3",12,120,"Profit factor: "+(lost>0 ? DoubleToString(won/lost,2) : "-"));
   Text("c4",12,138,total<50 ? "Too few to judge: aim for 50+" : won>lost ? "Positive so far. Keep tracking." : "Losing. Do not use real money.",clrGold);
   string clear[5]={"e","s","p","l","r"};
   for(int i=0;i<5;i++) Text(clear[i],260,66+i*18,"");
}
// Saves every new signal to MQL5/Files/SignalLog.csv
void LogSignal()
{
   int f=FileOpen("SignalLog.csv",FILE_READ|FILE_WRITE|FILE_CSV|FILE_ANSI,',');
   if(f==INVALID_HANDLE) return;
   FileSeek(f,0,SEEK_END);
   FileWrite(f,TimeToString(TimeCurrent()),_Symbol,EnumToString(_Period),action,
             DoubleToString(entry,_Digits),DoubleToString(sl,_Digits),DoubleToString(tp,_Digits),supN);
   FileClose(f);
}
void Draw()
{
   int width=(int)ChartGetInteger(0,CHART_WIDTH_IN_PIXELS);
   if(!moved){ X=onRight ? MathMax(10,width-510) : 10; Y=22; }
   ChartSetInteger(0,CHART_SHIFT,!moved&&onRight&&!hidden);
   if(!moved&&onRight&&!hidden) ChartSetDouble(0,CHART_SHIFT_SIZE,40);
   if(hidden){ Button("hide",0,0,130,26,"SHOW PANEL",C'0,200,255'); ChartRedraw(); return; }
   color c=action=="BUY" ? C'0,255,140' : action=="SELL" ? C'255,50,90' : C'255,190,0';
   Box("bg",0,0,500,286,clrBlack);
   Box("banner",8,8,380,50,C'14,14,14');
   Box("strip",8,8,5,50,c);
   Text("action",18,10,action+" "+_Symbol,c,18);
   Text("why",18,39,Advice());
   Button("move",396,8,96,23,"MOVE",C'0,200,255');
   Button("hide",396,35,96,23,"HIDE",C'0,200,255');
   for(int i=0;i<5;i++) Text("c"+(string)i,12,66+i*18,(pass[i] ? "YES  " : "no   ")+names[i],pass[i] ? clrLime : clrSilver);
   Button("info",396,70,96,28,!details ? "ANALYSIS" : !pro ? "PRO" : !supPage ? "SUPPORT" : "SIGNAL",C'0,200,255');
   for(int i=0;i<6;i++) Text("t"+(string)i,12+i*80,160,TFN[i]+(tfDir[i]>0 ? " UP" : tfDir[i]<0 ? " DOWN" : " ..."),tfDir[i]>0 ? clrLime : clrTomato);
   Text("e",260,66,"Entry  "+(entry>0 ? DoubleToString(entry,_Digits) : "-"));
   Text("s",260,84,"Stop   "+(sl>0 ? DoubleToString(sl,_Digits) : "-"),clrTomato);
   Text("p",260,102,"Target "+(tp>0 ? DoubleToString(tp,_Digits) : "-"),clrLime);
   Text("l",260,120,"Lots   "+(lots>0 ? DoubleToString(lots,2) : "-"));
   Text("r",260,138,"Risk   "+DoubleToString(risk,2)+"% of balance",clrSilver);
   if(details){ Details(); if(pro) Pro(); if(supPage) SupportView(); }
   Button("less",396,104,46,26,"RISK -",C'0,200,255');
   Button("more",446,104,46,26,"RISK +",C'0,200,255');
   Button("help",396,134,46,24,help ? "BACK" : "HELP",C'0,200,255');
   Button("whyb",446,134,46,24,"WHY",C'0,200,255');
   Tip("whyb","Show or hide the explanation.");
   if(help) Help();
   Button("stats",396,256,96,24,statsPage ? "BACK" : "MY STATS",C'0,200,255');
   Tip("stats","Results of your closed trades from this tool.");
   if(statsPage) Stats();
   Button("trade",8,182,200,32,action=="WAIT" ? "NO TRADE NOW" : "PLACE "+action,action=="WAIT" ? C'120,120,120' : c);
   Button("be",216,182,132,32,"BREAK EVEN",C'0,200,255');
   Button("close",356,182,136,32,"CLOSE TRADE",C'255,60,90');
   Tip("trade","Opens the signal trade with stop and target. Asks first.");
   Tip("be","Moves stop to your entry price when the trade is in profit.");
   Tip("close","Closes this tool's trade on this symbol. Asks first.");
   Tip("move","Snap left or right. Drag the signal banner to move anywhere.");
   Tip("hide","Hide the panel.");
   Tip("info","Switch between signal checks and market analysis.");
   Tip("less","Risk less per trade.");
   Tip("more","Risk more per trade (maximum 2%).");
   Tip("help","What each button does.");
   Text("n0",12,222,news[0],clrDeepSkyBlue,9);
   Text("n1",12,239,news[1],clrDeepSkyBlue,9);
   Text("st",12,262,note!="" ? note : "Today "+DoubleToString(Today(),2)+"   Spread "+DoubleToString(spread,0)+"% ATR   Support "+(string)supN+"/8",clrGold);
   if(showWhy) Paragraph();
   Level("lineSL",sl,clrTomato);
   Level("lineTP",tp,clrLime);
   ChartRedraw();
}
bool CanTrade()
{
   if(!TerminalInfoInteger(TERMINAL_TRADE_ALLOWED)||!MQLInfoInteger(MQL_TRADE_ALLOWED)){ note=!TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) ? "Press Algo Trading in toolbar" : "Press F7: tick Allow Algo Trading"; return false; }
   if(!AllowReal&&AccountInfoInteger(ACCOUNT_TRADE_MODE)==ACCOUNT_TRADE_MODE_REAL){ note="Blocked on real account"; return false; }
   return true;
}
// Closes (close=true) or moves stop to entry for this tool's trades
void Manage(bool close,double minMove=0)
{
   for(int i=PositionsTotal()-1;i>=0;i--)
   {
      ulong id=PositionGetTicket(i);
      if(id==0||PositionGetString(POSITION_SYMBOL)!=_Symbol||PositionGetInteger(POSITION_MAGIC)!=MAGIC) continue;
      if(close){ note=trade.PositionClose(id) ? "Close sent" : trade.ResultRetcodeDescription(); continue; }
      int d=PositionGetInteger(POSITION_TYPE)==POSITION_TYPE_BUY ? 1 : -1;
      double open=PositionGetDouble(POSITION_PRICE_OPEN),old=PositionGetDouble(POSITION_SL);
      if((PositionGetDouble(POSITION_PRICE_CURRENT)-open)*d>minMove && (old==0||(open-old)*d>0))
         note=trade.PositionModify(id,open,PositionGetDouble(POSITION_TP)) ? "Stop moved to entry" : trade.ResultRetcodeDescription();
   }
}
void Place()
{
   Analyze();
   string wanted=action;
   if(wanted=="WAIT"||lots<=0){ note="No valid trade now"; return; }
   if(!CanTrade()) return;
   if(Today()<=-AccountInfoDouble(ACCOUNT_BALANCE)*MaxDailyLoss/100){ note="Daily loss limit reached"; return; }
   for(int i=PositionsTotal()-1;i>=0;i--)
      if(PositionGetTicket(i)>0&&PositionGetString(POSITION_SYMBOL)==_Symbol&&PositionGetInteger(POSITION_MAGIC)==MAGIC)
      { note="A trade is already open"; return; }
   if(MessageBox(wanted+" "+DoubleToString(lots,2)+" "+_Symbol+"\nStop "+DoubleToString(sl,_Digits)+"\nTarget "+DoubleToString(tp,_Digits),"Confirm trade",MB_YESNO)!=IDYES) return;
   Analyze();
   if(action!=wanted||lots<=0){ note="Signal changed, not placed"; return; }
   bool sent=wanted=="BUY" ? trade.Buy(lots,_Symbol,0,sl,tp) : trade.Sell(lots,_Symbol,0,sl,tp);
   note=sent&&trade.ResultRetcode()==TRADE_RETCODE_DONE ? "Trade placed" : trade.ResultRetcodeDescription();
}
void Shift(int dx,int dy)
{
   dx=MathMax(dx,-X); dy=MathMax(dy,-Y);
   X+=dx; Y+=dy;
   for(int i=ObjectsTotal(0,0)-1;i>=0;i--)
   {
      string n=ObjectName(0,i,0);
      if(StringFind(n,P)!=0||ObjectGetInteger(0,n,OBJPROP_TYPE)==OBJ_HLINE) continue;
      ObjectSetInteger(0,n,OBJPROP_XDISTANCE,ObjectGetInteger(0,n,OBJPROP_XDISTANCE)+dx);
      ObjectSetInteger(0,n,OBJPROP_YDISTANCE,ObjectGetInteger(0,n,OBJPROP_YDISTANCE)+dy);
   }
   ChartRedraw();
}
void OnChartEvent(const int id,const long &l,const double &d,const string &s)
{
   if(id==CHARTEVENT_MOUSE_MOVE)
   {
      bool down=((int)StringToInteger(s)&1)!=0;
      int mx=(int)l,my=(int)d;
      if(down&&!wasDown&&!hidden&&mx>=X+8&&mx<=X+388&&my>=Y+8&&my<=Y+58)
      { dragging=true; moved=true; lastX=mx; lastY=my; ChartSetInteger(0,CHART_MOUSE_SCROLL,false); }
      if(down&&dragging) Shift(mx-lastX,my-lastY);
      if(down&&dragging){ lastX=mx; lastY=my; }
      if(!down&&dragging){ dragging=false; ChartSetInteger(0,CHART_MOUSE_SCROLL,true); Draw(); }
      wasDown=down;
      return;
   }
   if(id==CHARTEVENT_CHART_CHANGE){ Draw(); return; }
   if(id!=CHARTEVENT_OBJECT_CLICK||StringFind(s,P)!=0) return;
   ObjectSetInteger(0,s,OBJPROP_STATE,false);
   note="";
   if(s==P+"move"){ onRight=!onRight; moved=false; }
   if(s==P+"hide"){ hidden=!hidden; ObjectsDeleteAll(0,P); }
   if(s==P+"info"){ if(!details) details=true; else if(!pro) pro=true; else if(!supPage) supPage=true; else { details=false; pro=false; supPage=false; } help=false; }
   if(s==P+"help"){ help=!help; statsPage=false; }
   if(s==P+"stats"){ statsPage=!statsPage; help=false; }
   if(s==P+"whyb"){ showWhy=!showWhy; ObjectsDeleteAll(0,P); }
   if(s==P+"less"){ risk=MathMax(0.25,risk-0.25); Analyze(); }
   if(s==P+"more"){ risk=MathMin(2.0,risk+0.25); Analyze(); }
   if(s==P+"trade") Place();
   if(s==P+"be"&&CanTrade()) Manage(false);
   if(s==P+"close"&&CanTrade()&&MessageBox("Close this tool's "+_Symbol+" trade?","Confirm",MB_YESNO)==IDYES) Manage(true);
   Draw();
}
void OnTimer()
{
   Analyze();
   if(AutoBreakEven&&atr>0&&MQLInfoInteger(MQL_TRADE_ALLOWED)&&TerminalInfoInteger(TERMINAL_TRADE_ALLOWED)&&
      (AllowReal||AccountInfoInteger(ACCOUNT_TRADE_MODE)!=ACCOUNT_TRADE_MODE_REAL)) Manage(false,atr*SL_ATR);
   if(action!=last){ if(action!="WAIT") LogSignal(); if(action!="WAIT"&&PopupAlert) Alert(_Symbol+": "+action); last=action; note=""; }
   Draw();
}
