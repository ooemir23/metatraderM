//+------------------------------------------------------------------+
//|                                                       MRTALG.mq5 |
//|                    MT5 port of MRTALG.mq4 (Slope Direction Line) |
//+------------------------------------------------------------------+
#property copyright "MT5 port of MRTALG.mq4"
#property version   "1.00"

#property indicator_chart_window
#property indicator_buffers 3
#property indicator_plots   1

#property indicator_label1  "MRTALG"
#property indicator_type1   DRAW_COLOR_LINE
#property indicator_color1  clrLightBlue,clrTomato
#property indicator_style1  STYLE_SOLID
#property indicator_width1  2

input int                InpPeriod = 80;          // Period
input ENUM_MA_METHOD     InpMethod = MODE_LWMA;   // Method (3=LWMA)
input ENUM_APPLIED_PRICE InpPrice  = PRICE_CLOSE; // Price (0=Close)

double MRTALGBuffer[];
double ColorBuffer[];
double VectBuffer[];

int handle_half = INVALID_HANDLE;
int handle_full = INVALID_HANDLE;

//+------------------------------------------------------------------+
//| Custom indicator initialization function                         |
//+------------------------------------------------------------------+
int OnInit()
  {
   if(InpPeriod < 2)
     {
      Print("MRTALG: InpPeriod must be >= 2");
      return(INIT_PARAMETERS_INCORRECT);
     }

   SetIndexBuffer(0, MRTALGBuffer, INDICATOR_DATA);
   SetIndexBuffer(1, ColorBuffer,  INDICATOR_COLOR_INDEX);
   SetIndexBuffer(2, VectBuffer,   INDICATOR_CALCULATIONS);

   ArraySetAsSeries(MRTALGBuffer, false);
   ArraySetAsSeries(ColorBuffer,  false);
   ArraySetAsSeries(VectBuffer,   false);

   int half = MathMax(1, InpPeriod / 2);
   int p    = MathMax(1, (int)MathFloor(MathSqrt((double)InpPeriod)));
   PlotIndexSetInteger(0, PLOT_DRAW_BEGIN, InpPeriod + p - 2);
   PlotIndexSetDouble(0, PLOT_EMPTY_VALUE, EMPTY_VALUE);

   IndicatorSetString(INDICATOR_SHORTNAME, "MRTALG(" + IntegerToString(InpPeriod) + ")");

   handle_half = iMA(_Symbol, _Period, half, 0, InpMethod, InpPrice);
   handle_full = iMA(_Symbol, _Period, InpPeriod, 0, InpMethod, InpPrice);
   if(handle_half == INVALID_HANDLE || handle_full == INVALID_HANDLE)
     {
      Print("MRTALG: failed to create iMA handles");
      return(INIT_FAILED);
     }
   return(INIT_SUCCEEDED);
  }

//+------------------------------------------------------------------+
//| Custom indicator deinitialization function                       |
//+------------------------------------------------------------------+
void OnDeinit(const int reason)
  {
   if(handle_half != INVALID_HANDLE) IndicatorRelease(handle_half);
   if(handle_full != INVALID_HANDLE) IndicatorRelease(handle_full);
  }

//+------------------------------------------------------------------+
//| Custom indicator iteration function                              |
//+------------------------------------------------------------------+
int OnCalculate(const int rates_total,
                const int prev_calculated,
                const datetime &time[],
                const double &open[],
                const double &high[],
                const double &low[],
                const double &close[],
                const long &tick_volume[],
                const long &volume[],
                const int &spread[])
  {
   int p = MathMax(1, (int)MathFloor(MathSqrt((double)InpPeriod)));
   int first_valid = InpPeriod - 1;
   int draw_begin  = first_valid + p - 1;

   if(rates_total <= draw_begin)
      return(0);

   double halfMA[];
   double fullMA[];
   ArraySetAsSeries(halfMA, false);
   ArraySetAsSeries(fullMA, false);

   int copied_half = CopyBuffer(handle_half, 0, 0, rates_total, halfMA);
   int copied_full = CopyBuffer(handle_full, 0, 0, rates_total, fullMA);
   if(copied_half < rates_total || copied_full < rates_total)
      return(0);

   int start = (prev_calculated > 0) ? (prev_calculated - 1) : 0;
   if(start == 0)
     {
      for(int i = 0; i < draw_begin && i < rates_total; i++)
        {
         MRTALGBuffer[i] = EMPTY_VALUE;
         ColorBuffer[i]  = 0.0;
         VectBuffer[i]   = 0.0;
        }
     }

   // Stage 1: vect = 2 * MA(period/2, method) - MA(period, method)
   int v_start = MathMax(first_valid, start);
   for(int i = v_start; i < rates_total; i++)
      VectBuffer[i] = 2.0 * halfMA[i] - fullMA[i];

   // Stage 2: MA(vect, floor(sqrt(period)), method) — exact MRTALG.mq4 iMAOnArray
   if(InpMethod == MODE_EMA || InpMethod == MODE_SMMA)
     {
      // Recursive methods start from draw_begin when first initialized, or prev_calculated - 1
      int m_start = (prev_calculated > draw_begin) ? (prev_calculated - 1) : draw_begin;
      double k = 2.0 / (p + 1.0);
      for(int i = m_start; i < rates_total; i++)
        {
         if(i == draw_begin)
           {
            if(InpMethod == MODE_EMA)
              {
               double e = VectBuffer[first_valid];
               for(int j = first_valid + 1; j <= i; j++)
                  e = VectBuffer[j] * k + e * (1.0 - k);
               MRTALGBuffer[i] = e;
              }
            else
              {
               double sum = 0.0;
               for(int j = 0; j < p; j++)
                  sum += VectBuffer[i - j];
               MRTALGBuffer[i] = sum / p;
              }
           }
         else
           {
            if(InpMethod == MODE_EMA)
               MRTALGBuffer[i] = VectBuffer[i] * k + MRTALGBuffer[i - 1] * (1.0 - k);
            else
               MRTALGBuffer[i] = (MRTALGBuffer[i - 1] * (p - 1) + VectBuffer[i]) / p;
           }
        }
     }
   else
     {
      int m_start = MathMax(draw_begin, start);
      double w_den = p * (p + 1) / 2.0;
      for(int i = m_start; i < rates_total; i++)
        {
         if(InpMethod == MODE_SMA)
           {
            double sum = 0.0;
            for(int j = 0; j < p; j++)
               sum += VectBuffer[i - j];
            MRTALGBuffer[i] = sum / p;
           }
         else // MODE_LWMA (default)
           {
            double sum = 0.0;
            for(int j = 0; j < p; j++)
               sum += VectBuffer[i - j] * (p - j);
            MRTALGBuffer[i] = sum / w_den;
           }
        }
     }

   // Slope coloring: 0 = LightBlue (rising), 1 = Tomato (falling)
   int c_start = MathMax(draw_begin, start);
   for(int i = c_start; i < rates_total; i++)
     {
      if(i == draw_begin)
        {
         ColorBuffer[i] = 0.0;
        }
      else
        {
         ColorBuffer[i] = ColorBuffer[i - 1];
         if(MRTALGBuffer[i] > MRTALGBuffer[i - 1])
            ColorBuffer[i] = 0.0;
         else if(MRTALGBuffer[i] < MRTALGBuffer[i - 1])
            ColorBuffer[i] = 1.0;
        }
     }

   return(rates_total);
  }
//+------------------------------------------------------------------+
