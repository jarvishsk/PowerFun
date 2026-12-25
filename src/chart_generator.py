"""
可视化模块
使用Plotly生成交互式图表
"""

import plotly.graph_objects as go
from plotly.subplots import make_subplots
import pandas as pd
import numpy as np
from typing import Dict, List, Optional
from datetime import datetime, timedelta
import logging
import json

from src.config import ZONE_COLORS as _ZONE_COLORS
from src.lap_history_stats import LAP_RESIDUAL_MIN_M
from src.utils import format_pace_mmss

logger = logging.getLogger(__name__)

# P20-P80 阴影带每公里样本门槛（配速图/心率图共用）
# 以每公里有效样本为唯一门槛，与 IQR 过滤启用条件一致；
# 残圈过滤 + IQR + 边缘平滑继续控制异常值和末段波动。
BAND_MIN_SAMPLES = 10


class ChartGenerator:
    """图表生成器"""

    HR_ZONE_COLORS = {
        'Z1-有氧基础': _ZONE_COLORS['Z1'],
        'Z2-有氧耐力': _ZONE_COLORS['Z2'],
        'Z3-乳酸阈值': _ZONE_COLORS['Z3'],
        'Z4-无氧耐力': _ZONE_COLORS['Z4'],
        'Z5-最大强度': _ZONE_COLORS['Z5'],
    }

    CATEGORY_COLORS = {
        'easy_run': '#808080',
        'aerobic_run': '#87CEEB',
        'lsd': '#4169E1',
        'full_marathon': '#FFD700',
        'half_marathon': '#FFD700',
        'race_event': '#FFD700',
        'race': '#FFD700'
    }

    CAT_NAME_MAP = {
        'easy_run': '轻松跑',
        'aerobic_run': '有氧耐力',
        'lsd': 'LSD',
        'full_marathon': '比赛',
        'half_marathon': '比赛',
        'race_event': '比赛'
    }

    def __init__(self, max_points: int = 50):
        self.max_points = max_points
        # 公共布局样式
        self._common_layout_style = {
            'template': 'plotly_white',
            'legend': dict(orientation='h', yanchor='bottom', y=1.02, xanchor='center', x=0.5)
        }

    def _to_js_dict(self, fig_dict: Dict) -> Dict:
        """将Plotly字典转换为可JSON序列化的字典"""
        return json.loads(json.dumps(fig_dict, default=lambda x: x.tolist() if hasattr(x, 'tolist') else str(x) if isinstance(x, pd.Timestamp) else x))

    def _format_pace(self, seconds) -> str:
        """将秒数转换为分:秒格式"""
        return format_pace_mmss(seconds)

    def _get_recent_months(self, df: pd.DataFrame, months: int = 12) -> pd.DataFrame:
        """获取最近N个月的数据"""
        if df.empty or 'year_month' not in df.columns:
            return df

        unique_months = sorted(df['year_month'].unique())
        if len(unique_months) > months:
            recent_months = unique_months[-months:]
            return df[df['year_month'].isin(recent_months)]
        return df

    def create_pace_hr_trend_chart(self, df: pd.DataFrame) -> Dict:
        """
        创建配速-心率趋势图
        - 横轴刻度竖排显示
        - 鼠标悬停配速显示为分:秒格式
        - 按钮放到图表外面
        """
        if df.empty:
            return {}

        df = df.copy().sort_values('date')
        df['date_str'] = df['date'].dt.strftime('%m-%d')

        # 计算各时间范围
        now = datetime.now()
        ts_3m = now - timedelta(days=90)
        ts_6m = now - timedelta(days=180)
        ts_1y = now - timedelta(days=365)
        ts_ytd = datetime(now.year, 1, 1)

        # 筛选各时间范围的数据
        df_all = df
        df_1y = df[df['date'] >= ts_1y]
        df_ytd = df[df['date'] >= ts_ytd]
        df_6m = df[df['date'] >= ts_6m]
        df_3m = df[df['date'] >= ts_3m]

        time_ranges = {
            'all': df_all,
            '1y': df_1y,
            'ytd': df_ytd,
            '6m': df_6m,
            '3m': df_3m
        }

        # 4种类型:轻松跑、有氧耐力、LSD、比赛(合并全马半马赛事)
        cat_list = ['easy_run', 'aerobic_run', 'lsd', 'race']
        date_range_list = ['all', '1y', 'ytd', '6m', '3m']

        fig = make_subplots(specs=[[{"secondary_y": True}]])

        # 为每个(类型,日期范围)组合创建2个trace(配速+心率)
        for cat in cat_list:
            if cat == 'race':
                color = '#FFD700'
                cat_name = '比赛'
            else:
                color = self.CATEGORY_COLORS.get(cat, '#4169E1')
                cat_name = self.CAT_NAME_MAP.get(cat, cat)

            for date_range in date_range_list:
                range_df = time_ranges[date_range]

                if cat == 'race':
                    cat_df = range_df[range_df['category'].isin(['full_marathon', 'half_marathon', 'race_event'])]
                else:
                    cat_df = range_df[range_df['category'] == cat]

                # 默认显示:轻松跑 + 全部
                is_visible = (cat == 'easy_run' and date_range == 'all')

                if len(cat_df) > 0:
                    # 添加配速格式化列
                    cat_df = cat_df.copy()
                    cat_df['pace_fmt'] = cat_df['avg_pace_sec'].apply(self._format_pace)

                    cat_df = cat_df.copy()
                    cat_df['seq'] = range(1, len(cat_df) + 1)
                    # 配速曲线 - hover显示分:秒格式
                    fig.add_trace(go.Scatter(
                        x=cat_df['seq'].tolist(),
                        y=cat_df['avg_pace_sec'].tolist(),
                        mode='lines+markers',
                        name=f"{cat_name}",
                        line=dict(color=color, width=2),
                        line_shape='spline',
                        marker=dict(size=8, color=color),
                        visible=is_visible,
                        hovertemplate="<b>%{customdata[0]}</b><br>第%{customdata[3]}次<br>日期: %{customdata[1]}<br>配速: %{customdata[2]}<extra></extra>",
                        customdata=np.stack([cat_df['title'].values, cat_df['date_str'].values, cat_df['pace_fmt'].values, cat_df['seq'].astype(str).values], axis=-1)
                    ), secondary_y=False)

                    # 心率曲线
                    fig.add_trace(go.Scatter(
                        x=cat_df['seq'].tolist(),
                        y=cat_df['avg_hr'].tolist(),
                        mode='lines+markers',
                        name=f"{cat_name} - 心率",
                        line=dict(color=color, width=2, dash='dash'),
                        line_shape='spline',
                        marker=dict(size=6, color=color, symbol='diamond'),
                        visible=is_visible,
                        hovertemplate="<b>%{customdata}</b><br>日期: %{x}<br>心率: %{y} bpm<extra></extra>",
                        customdata=cat_df['title'].values,
                        showlegend=False
                    ), secondary_y=True)
                else:
                    # 添加空trace保持索引一致
                    fig.add_trace(go.Scatter(x=[], y=[], visible=False), secondary_y=False)
                    fig.add_trace(go.Scatter(x=[], y=[], visible=False, showlegend=False), secondary_y=True)

        total_traces = len(fig.data)
        traces_per_combo = 2

        # 生成指定(类型,日期范围)的visible列表
        def make_visible(cat_idx: int, date_idx: int) -> List[bool]:
            visible = [False] * total_traces
            start_idx = (cat_idx * 5 + date_idx) * traces_per_combo
            visible[start_idx] = True
            visible[start_idx + 1] = True
            return visible

        # 把可见性矩阵作为图表数据的一部分返回
        cat_labels = ['轻松跑', '有氧耐力', 'LSD', '比赛']
        date_labels = ['全部', '近一年', '今年以来', '近半年', '近三个月']

        visibility_matrix = {}
        for cat_idx in range(len(cat_labels)):
            for date_idx in range(len(date_labels)):
                key = f"{cat_idx}_{date_idx}"
                visibility_matrix[key] = make_visible(cat_idx, date_idx)

        # 找到最大序列数
        max_seq = df['date'].nunique()
        tick_vals = [1] + list(range(5, max_seq + 5, 5))
        tick_texts = [str(t) for t in tick_vals]

        # 根据实际配速数据动态生成 Y 轴刻度（15 秒间隔，范围向外取整到 15 的倍数）
        pace_min = df['avg_pace_sec'].dropna().min()
        pace_max = df['avg_pace_sec'].dropna().max()
        # 处理空数据/异常值兜底
        if pd.isna(pace_min) or pd.isna(pace_max):
            pace_min, pace_max = 300, 480
        pace_lo = int((max(pace_min - 30, 0)) // 15) * 15
        pace_hi = int((pace_max + 30) // 15 + 1) * 15
        pace_tick_vals = list(range(pace_lo, pace_hi + 1, 15))
        pace_tick_texts = [self._format_pace(v) for v in pace_tick_vals]

        fig.update_layout(
            title=None,
            xaxis=dict(
                tickangle=0,
                tickmode='array',
                tickvals=tick_vals,
                ticktext=tick_texts,
            ),
            yaxis=dict(
                title='配速',
                autorange='reversed',
                tickformat='%M:%S',
                tickmode='array',
                tickvals=pace_tick_vals,
                ticktext=pace_tick_texts,
                range=[pace_hi, pace_lo]
            ),
            **self._common_layout_style,
            yaxis2=dict(title='心率 (bpm)', range=[120, 180]),
            hovermode='x unified',
            height=500,
            margin=dict(l=80, r=60, t=120, b=80),
        )

        fig_dict = fig.to_dict()
        # 把筛选数据放在顶层,不放在 layout 中
        fig_dict['_pace_hr_filter'] = {
            'cat_labels': cat_labels,
            'date_labels': date_labels,
            'visibility_matrix': visibility_matrix
        }

        return self._to_js_dict(fig_dict)

    def create_monthly_volume_chart(self, df: pd.DataFrame) -> Dict:
        """创建月跑量柱状图 - yy-mm格式"""
        if df.empty or 'year_month' not in df.columns:
            return {}

        df_recent = self._get_recent_months(df, 12)
        monthly = df_recent.groupby('year_month')['distance'].sum().reset_index()
        monthly = monthly.sort_values('year_month')

        # 转换为yymm紧凑格式字符串（无分隔符，防标签拥挤）
        monthly['year_month_str'] = monthly['year_month'].astype(str).apply(
            lambda x: f"{x[2:4]}{x[5:7]}"
        )

        fig = go.Figure()
        fig.add_trace(go.Bar(
            x=monthly['year_month_str'].tolist(),
            y=monthly['distance'].tolist(),
            marker_color='#4169E1',
            opacity=0.8,
            hovertemplate="%{x}: %{y:.1f} km<extra></extra>"
        ))

        fig.update_layout(
            title=None,
            xaxis=dict(tickangle=0, title=None, type='category', tickfont=dict(size=11)),
            yaxis=dict(title='跑量 (km)'),
            height=400,
            **self._common_layout_style
        )

        return self._to_js_dict(fig.to_dict())

    def _prepare_time_ranges(self, df):
        """计算各时间范围数据"""
        now = datetime.now()
        return {
            'all': df,
            '3m': df[df['date'] >= now - timedelta(days=90)],
            '6m': df[df['date'] >= now - timedelta(days=180)],
            'ytd': df[df['date'] >= datetime(now.year, 1, 1)],
            '1y': df[df['date'] >= now - timedelta(days=365)]
        }

    def _create_pie_fig(self, range_data_dict):
        """根据 range_data 创建饼图"""
        fig = go.Figure()

        for range_key in ['all', '3m', '6m', 'ytd', '1y']:
            fig.add_trace(go.Pie(
                labels=range_data_dict[range_key]['labels'],
                values=range_data_dict[range_key]['values'],
                marker_colors=range_data_dict[range_key]['colors'],
                hole=0.4,
                textinfo='label+percent',
                textposition='outside',
                hovertemplate="%{label}<br>%{value:.1f} 分钟<br>%{percent}<extra></extra>",
                visible=(range_key == 'all')
            ))

        fig.update_layout(
            title=None,
            height=400,
            showlegend=False,
            # 增加顶部margin,给按钮留出空间
            margin=dict(l=40, r=40, t=100, b=40),
            template='plotly_white',
            updatemenus=[
                dict(
                    type='buttons',
                    direction='right',
                    x=0.5,
                    y=1.12,  # 放到图表外面
                    xanchor='center',
                    yanchor='bottom',
                    showactive=True,
                    buttons=list([
                        dict(label='全部', method='update', args=[{'visible': [True, False, False, False, False]}]),
                        dict(label='近三个月', method='update', args=[{'visible': [False, True, False, False, False]}]),
                        dict(label='近半年', method='update', args=[{'visible': [False, False, True, False, False]}]),
                        dict(label='今年以来', method='update', args=[{'visible': [False, False, False, True, False]}]),
                        dict(label='近一年', method='update', args=[{'visible': [False, False, False, False, True]}])
                    ])
                )
            ]
        )

        return fig

    def create_hr_zone_pie_chart(self, df: pd.DataFrame) -> Dict:
        """创建心率分布饼图(带时间筛选)- 按钮放到图表外面"""
        if df.empty:
            return {}

        # 检查是否有所需的心率区间时长字段
        hr_zone_cols = ['hr_zone_1_sec', 'hr_zone_2_sec', 'hr_zone_3_sec', 'hr_zone_4_sec', 'hr_zone_5_sec']
        if not all(col in df.columns for col in hr_zone_cols):
            # 如果没有API提供的字段,直接返回空字典,不再回退到旧逻辑
            return {}

        # 使用新的API字段
        zone_order = ['Z1-有氧基础', 'Z2-有氧耐力', 'Z3-乳酸阈值', 'Z4-无氧耐力', 'Z5-最大强度']
        zone_names = ['Z1', 'Z2', 'Z3', 'Z4', 'Z5']

        # 准备各时间范围的数据
        date_ranges = self._prepare_time_ranges(df)

        range_data = {}
        for range_key, range_df in date_ranges.items():
            if range_df.empty:
                range_data[range_key] = {'labels': [], 'values': [], 'colors': []}
                continue

            # 对每个时间范围,汇总各区间秒数
            zone_seconds = {
                'Z1': range_df['hr_zone_1_sec'].sum() if 'hr_zone_1_sec' in range_df.columns else 0,
                'Z2': range_df['hr_zone_2_sec'].sum() if 'hr_zone_2_sec' in range_df.columns else 0,
                'Z3': range_df['hr_zone_3_sec'].sum() if 'hr_zone_3_sec' in range_df.columns else 0,
                'Z4': range_df['hr_zone_4_sec'].sum() if 'hr_zone_4_sec' in range_df.columns else 0,
                'Z5': range_df['hr_zone_5_sec'].sum() if 'hr_zone_5_sec' in range_df.columns else 0,
            }

            # 过滤值为 0 的区间
            filtered_zones = {k: v for k, v in zone_seconds.items() if v > 0}

            # 秒转分钟
            zone_minutes = {k: v / 60.0 for k, v in filtered_zones.items()}

            # 构建标签、值和颜色列表
            labels = []
            values = []
            colors = []

            for i, zone_name in enumerate(zone_names):
                if zone_name in zone_minutes:
                    labels.append(zone_order[i])  # Z1-有氧基础, Z2-有氧耐力, ...
                    values.append(zone_minutes[zone_name])
                    colors.append(self.HR_ZONE_COLORS[zone_order[i]])

            range_data[range_key] = {
                'labels': labels,
                'values': values,
                'colors': colors
            }

        fig = self._create_pie_fig(range_data)

        return self._to_js_dict(fig.to_dict())

    def create_category_pie_chart(self, df: pd.DataFrame) -> Dict:
        """创建跑分类别分布饼图(带时间筛选)- 按钮放到图表外面"""
        if df.empty or 'category' not in df.columns:
            return {}

        now = datetime.now()
        date_ranges = {
            'all': df,
            '3m': df[df['date'] >= now - timedelta(days=90)],
            '6m': df[df['date'] >= now - timedelta(days=180)],
            'ytd': df[df['date'] >= datetime(now.year, 1, 1)],
            '1y': df[df['date'] >= now - timedelta(days=365)]
        }

        range_data = {}
        for range_key, range_df in date_ranges.items():
            if range_df.empty:
                range_data[range_key] = {'labels': [], 'values': [], 'colors': []}
                continue

            cat_data = range_df.groupby(['category', 'category_name', 'category_color']).size().reset_index(name='count')

            range_data[range_key] = {
                'labels': cat_data['category_name'].tolist(),
                'values': cat_data['count'].tolist(),
                'colors': cat_data['category_color'].tolist()
            }

        fig = go.Figure()

        for range_key in ['all', '3m', '6m', 'ytd', '1y']:
            fig.add_trace(go.Pie(
                labels=range_data[range_key]['labels'],
                values=range_data[range_key]['values'],
                marker_colors=range_data[range_key]['colors'],
                hole=0.3,
                textinfo='label+percent',
                textposition='outside',
                hovertemplate="%{label}<br>%{value} 次<br>%{percent}<extra></extra>",
                visible=(range_key == 'all')
            ))

        fig.update_layout(
            title=None,
            height=400,
            showlegend=False,
            # 增加顶部margin,给按钮留出空间
            margin=dict(l=40, r=40, t=100, b=40),
            template='plotly_white',
            updatemenus=[
                dict(
                    type='buttons',
                    direction='right',
                    x=0.5,
                    y=1.12,  # 放到图表外面
                    xanchor='center',
                    yanchor='bottom',
                    showactive=True,
                    buttons=list([
                        dict(label='全部', method='update', args=[{'visible': [True, False, False, False, False]}]),
                        dict(label='近三个月', method='update', args=[{'visible': [False, True, False, False, False]}]),
                        dict(label='近半年', method='update', args=[{'visible': [False, False, True, False, False]}]),
                        dict(label='今年以来', method='update', args=[{'visible': [False, False, False, True, False]}]),
                        dict(label='近一年', method='update', args=[{'visible': [False, False, False, False, True]}])
                    ])
                )
            ]
        )

        return self._to_js_dict(fig.to_dict())

    def create_hr_zone_stacked_bar(self, df: pd.DataFrame) -> Dict:
        """创建心率区间堆叠柱状图 - yy-mm格式"""
        if df.empty or 'year_month' not in df.columns:
            return {}
        
        # 检查是否有所需的心率区间时长字段
        hr_zone_cols = ['hr_zone_1_sec', 'hr_zone_2_sec', 'hr_zone_3_sec', 'hr_zone_4_sec', 'hr_zone_5_sec']
        if not all(col in df.columns for col in hr_zone_cols):
            # 如果没有API提供的字段，直接返回空字典，不再回退到旧逻辑
            return {}
        
        # 使用新的API字段
        df_recent = self._get_recent_months(df, 12)
        
        # 按 year_month 分组，对 hr_zone_1~5_sec 分别求和
        monthly_hr = df_recent.groupby('year_month').agg({
            'hr_zone_1_sec': 'sum',
            'hr_zone_2_sec': 'sum',
            'hr_zone_3_sec': 'sum',
            'hr_zone_4_sec': 'sum',
            'hr_zone_5_sec': 'sum',
        })
        
        # 秒转分钟：monthly_hr = monthly_hr / 60
        monthly_hr = monthly_hr / 60
        
        # 使用安全映射重命名
        rename_map = {
            'hr_zone_1_sec': 'Z1-有氧基础',
            'hr_zone_2_sec': 'Z2-有氧耐力',
            'hr_zone_3_sec': 'Z3-乳酸阈值',
            'hr_zone_4_sec': 'Z4-无氧耐力',
            'hr_zone_5_sec': 'Z5-最大强度',
        }
        monthly_hr = monthly_hr.rename(columns=rename_map)
        
        pivot_df = monthly_hr
        
        # 转换为yymm紧凑格式字符串（无分隔符，防标签拥挤）
        x_labels = [f"{str(idx)[2:4]}{str(idx)[5:7]}" for idx in pivot_df.index]
        
        fig = go.Figure()
        
        for zone in pivot_df.columns:
            color = self.HR_ZONE_COLORS.get(zone, '#999999')
            fig.add_trace(go.Bar(
                name=zone,
                x=x_labels,
                y=pivot_df[zone].tolist(),
                marker_color=color,
                hovertemplate=f"{zone}<br>%{{x}}: %{{y:.1f}} 分钟<extra></extra>"
            ))
        
        fig.update_layout(
            title=None,
            xaxis=dict(tickangle=0, title=None, type='category', tickfont=dict(size=11)),
            yaxis=dict(title='时长 (分钟)'),
            barmode='stack',
            legend_traceorder='reversed',
            height=450,
            **self._common_layout_style
        )
        
        return self._to_js_dict(fig.to_dict())

    def create_vr_gct_trend_chart(self, df: pd.DataFrame) -> Dict:
        """创建垂直振幅比 & 触地时间双轴趋势图
        - X 轴：日期（全部跑步记录）
        - 左 Y 轴：vertical_ratio（%），右 Y 轴：ground_contact_time（ms）
        - 缺失值为断点（Plotly 默认 connectgaps=False，不填 0）
        """
        if df.empty:
            return {}

        has_vr = 'vertical_ratio' in df.columns and df['vertical_ratio'].notna().any()
        has_gct = 'ground_contact_time' in df.columns and df['ground_contact_time'].notna().any()
        if not has_vr and not has_gct:
            return {}

        df = df.copy().sort_values('date', kind='stable').reset_index(drop=True)

        def rolling_valid_5(column):
            """每个有效点仅使用当时及之前的 5 个有效值，不使用未来数据。"""
            values = pd.to_numeric(df[column], errors='coerce')
            result = pd.Series(np.nan, index=df.index, dtype=float)
            history = []
            for idx, value in values.items():
                if pd.isna(value):
                    continue
                history.append(float(value))
                if len(history) >= 5:
                    result.at[idx] = float(np.mean(history[-5:]))
            return result

        vr_average = rolling_valid_5('vertical_ratio') if has_vr else None
        gct_average = rolling_valid_5('ground_contact_time') if has_gct else None
        fig = make_subplots(specs=[[{"secondary_y": True}]])

        if has_vr:
            fig.add_trace(go.Scatter(
                x=df['date'].tolist(),
                y=df['vertical_ratio'].tolist(),
                mode='lines+markers',
                name='垂直振幅比·单次 (%)',
                line=dict(color='#4169E1', width=1, shape='spline', smoothing=0.8),
                marker=dict(size=5, color='#4169E1'), opacity=0.45,
                customdata=vr_average.tolist(),
                hovertemplate=("日期: %{x|%Y-%m-%d}<br>垂直振幅比: %{y:.1f}%"
                               "<br>近 5 次均线: %{customdata:.1f}%<extra></extra>")
            ), secondary_y=False)
            fig.add_trace(go.Scatter(
                x=df['date'].tolist(), y=vr_average.tolist(),
                mode='lines', name='垂直振幅比·近 5 次均线',
                line=dict(color='#214fbd', width=1),
                connectgaps=False,
                hovertemplate=("日期: %{x|%Y-%m-%d}<br>垂直振幅比近 5 次均线: %{y:.1f}%"
                               "<extra></extra>")
            ), secondary_y=False)

        if has_gct:
            fig.add_trace(go.Scatter(
                x=df['date'].tolist(),
                y=df['ground_contact_time'].tolist(),
                mode='lines+markers',
                name='触地时间·单次 (ms)',
                line=dict(color='#FF6B6B', width=1, dash='dash', shape='spline', smoothing=0.8),
                marker=dict(size=5, color='#FF6B6B', symbol='diamond'), opacity=0.45,
                customdata=gct_average.tolist(),
                hovertemplate=("日期: %{x|%Y-%m-%d}<br>触地时间: %{y:.0f} ms"
                               "<br>近 5 次均线: %{customdata:.0f} ms<extra></extra>")
            ), secondary_y=True)
            fig.add_trace(go.Scatter(
                x=df['date'].tolist(), y=gct_average.tolist(),
                mode='lines', name='触地时间·近 5 次均线',
                line=dict(color='#c93838', width=1),
                connectgaps=False,
                hovertemplate=("日期: %{x|%Y-%m-%d}<br>触地时间近 5 次均线: %{y:.0f} ms"
                               "<extra></extra>")
            ), secondary_y=True)

        # 双轴范围错开：VR 线压在下部、GCT 线抬在上部，避免视觉重叠（不改数据本身）
        yaxis_cfg = dict(title='垂直振幅比 (%)')
        yaxis2_cfg = dict(title='触地时间 (ms)')
        if has_vr and has_gct:
            vr_vals = df['vertical_ratio'].dropna()
            gct_vals = df['ground_contact_time'].dropna()
            vr_span = max(vr_vals.max() - vr_vals.min(), 0.5)
            gct_span = max(gct_vals.max() - gct_vals.min(), 5.0)
            yaxis_cfg['range'] = [
                round(max(0, vr_vals.min() - 0.2 * vr_span), 1),
                round(vr_vals.min() + 2.6 * vr_span, 1),
            ]
            yaxis2_cfg['range'] = [
                round(gct_vals.min() - 1.6 * gct_span, 1),
                round(gct_vals.max() + 0.3 * gct_span, 1),
            ]

        fig.update_layout(
            title=None,
            xaxis=dict(tickangle=0, title=None, type='date', tickformat='%m-%d'),
            yaxis=yaxis_cfg,
            yaxis2=yaxis2_cfg,
            height=400,
            hovermode='x unified',
            **self._common_layout_style
        )

        return self._to_js_dict(fig.to_dict())

    def create_training_effect_chart(self, df: pd.DataFrame) -> Dict:
        """
        创建训练效果面积趋势图 + vO2max 趋势线
        - 上线：有氧 + 无氧 总和（平滑折线）
        - 下线：仅有氧效果（平滑折线）
        - 两线之间红色填充（宽度 = 无氧训练占比）
        - 左轴：训练效果评分 3-6，保留三条参考线
        - 右轴：vO2max 趋势线（橙色虚线）
        """
        if df.empty:
            return {}

        # 检查是否有训练效果数据
        has_aerobic = 'aerobic_training_effect' in df.columns and df['aerobic_training_effect'].notna().any()
        has_anaerobic = 'anaerobic_training_effect' in df.columns and df['anaerobic_training_effect'].notna().any()

        if not has_aerobic and not has_anaerobic:
            return {}

        df = df.copy().sort_values('date')
        # 6.2：仅以数据快照中最新活动日期为锚，展示层保留前 6 个自然月。
        # 不回写主表，也不影响其他图表；有氧／无氧／合计／VO2max 共用此窗口。
        latest_activity_date = pd.Timestamp(df['date'].max())
        window_start = latest_activity_date - pd.DateOffset(months=6)
        df = df[df['date'] >= window_start].copy()
        if df.empty:
            return {}

        # 计算有氧 + 无氧总和
        if has_aerobic and has_anaerobic:
            df['total_te'] = df['aerobic_training_effect'] + df['anaerobic_training_effect']
        elif has_aerobic:
            df['total_te'] = df['aerobic_training_effect']
        else:
            df['total_te'] = df['anaerobic_training_effect']

        fig = go.Figure()

        # 计算有氧 + 无氧总和
        # 使用原始数据（不 smoothing）
        total_values = df['total_te'].tolist()
        aerobic_values = df['aerobic_training_effect'].tolist()

        # 上线：有氧 + 无氧（填充到下线）
        fig.add_trace(go.Scatter(
            x=df['date'].tolist(),
            y=total_values,
            mode='lines',
            name='有氧+无氧',
            fill=None,
            line=dict(color='#FF6B6B', width=2, shape='spline'),
            hovertemplate="<b>%{customdata}</b><br>日期: %{x|%Y-%m-%d}<br>有氧+无氧: %{y:.1f}<extra></extra>",
            customdata=df['title'].values
        ))

        # 下线：有氧效果（填充到上线，形成区域）
        fig.add_trace(go.Scatter(
            x=df['date'].tolist(),
            y=aerobic_values,
            mode='lines',
            name='有氧效果',
            fill='tonexty',
            fillcolor='rgba(255, 107, 107, 0.25)',
            line=dict(color='#4169E1', width=2, shape='spline'),
            hovertemplate="<b>%{customdata}</b><br>日期: %{x|%Y-%m-%d}<br>有氧效果: %{y:.1f}<extra></extra>",
            customdata=df['title'].values
        ))

        # vO2max 趋势线（右轴）
        has_vo2 = 'vO2_max' in df.columns and df['vO2_max'].notna().any()
        if has_vo2:
            vo2_values = df['vO2_max'].fillna(0).tolist()
            if len(df) >= 3:
                vo2_smooth = df['vO2_max'].rolling(window=5, center=True, min_periods=1).mean().tolist()
            else:
                vo2_smooth = vo2_values
            fig.add_trace(go.Scatter(
                x=df['date'].tolist(),
                y=vo2_smooth,
                mode='lines',
                name='VO2max',
                yaxis='y2',
                line=dict(color='#2ECC71', width=2, dash='dash', shape='spline'),
                hovertemplate="<b>%{customdata}</b><br>日期: %{x|%Y-%m-%d}<br>VO2max: %{y:.0f}<extra></extra>",
                customdata=df['title'].values
            ))

        # 添加参考线（Garmin 官方 TE 标准）
        fig.add_hline(y=3.0, line_dash="dot", line_color="#cccccc",
                      annotation_text="提升体能")
        fig.add_hline(y=4.0, line_dash="dot", line_color="#999999",
                      annotation_text="高度提升")
        fig.add_hline(y=5.0, line_dash="dot", line_color="#FF6B6B",
                      annotation_text="过度训练")

        # 配置双 Y 轴
        if has_vo2:
            vo2_min = float(df['vO2_max'].min())
            vo2_max = float(df['vO2_max'].max())
            y2_range = [int(vo2_min - 1), int(vo2_max + 1)]
            fig.update_layout(
                yaxis2=dict(
                    title=dict(text='VO2max', font=dict(color='#2ECC71')),
                    side='right',
                    overlaying='y',
                    range=y2_range,
                    showgrid=False,
                    tickfont=dict(color='#2ECC71'),
                )
            )

        fig.update_layout(
            title=None,
            xaxis=dict(tickangle=0, title=None, type='date', tickformat='%m-%d'),
            yaxis=dict(title='训练效果评分', range=[3, 8.5]),
            height=400,
            hovermode='x unified',
            **self._common_layout_style
        )

        return self._to_js_dict(fig.to_dict())

    @staticmethod
    def _eff_temp_c(row) -> Optional[float]:
        """有效气温（°C）：优先 Connect 活动天气（气象站实测），手表温度兜底。"""
        w = row.get('weather_temp_c')
        if w is not None and not pd.isna(w):
            return float(w)
        mn, mx = row.get('min_temperature'), row.get('max_temperature')
        if mn is None or mx is None or pd.isna(mn) or pd.isna(mx):
            return None
        return (float(mn) + float(mx)) / 2

    def _prepare_temp_data(self, df: pd.DataFrame) -> pd.DataFrame:
        """准备气温+心率+配速的衍生数据"""
        if df.empty:
            return pd.DataFrame()
        temp_df = df.dropna(subset=['avg_hr', 'avg_pace_sec']).copy()
        temp_df['_eff_temp'] = temp_df.apply(self._eff_temp_c, axis=1)
        temp_df = temp_df.dropna(subset=['_eff_temp'])
        if len(temp_df) < 3:
            return pd.DataFrame()
        temp_df['mid_temp'] = temp_df['_eff_temp']
        temp_df['pace_min'] = temp_df['avg_pace_sec'] / 60.0
        # 效率 = 时速(m/h) ÷ 心率(bpm) = (3600×1000/配速秒) ÷ 心率 = 3600000 / (配速秒×心率)
        temp_df['hr_pace_ratio'] = 3600000.0 / (temp_df['avg_hr'] * temp_df['avg_pace_sec'])
        return temp_df

    def create_temp_hr_scatter_chart(self, df: pd.DataFrame) -> Dict:
        """
        气温-心率影响分析（双轴时间序列）
        - X 轴：日期（MM-DD 格式）
        - 左 Y 轴：心率配速比
        - 右 Y 轴：气温区间填充
        - 按跑类筛选，默认轻松跑，轻松跑排在最前面
        - 平滑曲线
        """
        temp_df = self._prepare_temp_data(df)
        if temp_df.empty or len(temp_df) < 3:
            return {}

        temp_df = temp_df.copy().sort_values('date')
        temp_df['date_str'] = temp_df['date'].dt.strftime('%m-%d')

        fig = make_subplots(specs=[[{"secondary_y": True}]])

        # 合并全马和半马为同一个跑类（必须在 cat_order 之前）
        temp_df.loc[temp_df['category'].isin(['full_marathon', 'half_marathon']), 'category'] = 'race'

        # 跑类排序：轻松跑排最前
        all_cats = temp_df['category'].unique().tolist()
        cat_order = ['easy_run'] + [c for c in all_cats if c != 'easy_run']

        cat_label_map = {
            'easy_run': '轻松跑',
            'aerobic_run': '有氧耐力跑',
            'lsd': 'LSD长距离',
            'race': '比赛',
        }

        # 为每个跑类独立编号次数序列（按日期排序，该跑类自己的次数）
        # 同时构建气温数据（按日期，需要映射到各跑类的次数序号上）
        daily_temp = temp_df.groupby('date').agg(
            min_temp=('_eff_temp', 'min'),
            max_temp=('_eff_temp', 'max')
        ).reset_index().sort_values('date')

        for cat in cat_order:
            color = self.CATEGORY_COLORS.get(cat, '#667eea')
            cat_label = cat_label_map.get(cat, cat)
            cat_data = temp_df[temp_df['category'] == cat].sort_values('date').copy()
            is_visible = (cat == 'easy_run')

            if len(cat_data) > 0:
                # 按该跑类自己的日期排序编号（1, 2, 3...）
                cat_data = cat_data.reset_index(drop=True)
                cat_data['cat_seq'] = range(1, len(cat_data) + 1)
                # 把日期映射到气温
                cat_data = cat_data.merge(daily_temp, on='date', how='left')
                fig.add_trace(go.Scatter(
                    x=cat_data['cat_seq'].tolist(),
                    y=cat_data['hr_pace_ratio'].tolist(),
                    mode='lines+markers',
                    name=cat_label,
                    line=dict(color=color, width=2),
                    line_shape='spline',
                    marker=dict(size=6, color=color),
                    visible=is_visible,
                    customdata=list(zip(cat_data['title'], cat_data['date_str'].astype(str), cat_data['distance'].astype(float))),
                    hovertemplate="<b>%{customdata[0]}</b><br>第%{x}次<br>日期: %{customdata[1]}<br>效率: %{y:.0f} (m/h)/bpm<br>距离: %{customdata[2]:.2f} km<extra></extra>"
                ), secondary_y=False)

                # 每个跑类的气温填充（右轴）—— 用该跑类自己的次数序列
                fig.add_trace(go.Scatter(
                    x=cat_data['cat_seq'].tolist(),
                    y=cat_data['max_temp'].tolist(),
                    mode='lines',
                    line=dict(width=0),
                    showlegend=False,
                    yaxis='y2',
                    visible=is_visible,
                    fillcolor='rgba(255, 165, 0, 0.15)',
                    hoverinfo='skip',
                ), secondary_y=True)
                fig.add_trace(go.Scatter(
                    x=cat_data['cat_seq'].tolist(),
                    y=cat_data['min_temp'].tolist(),
                    mode='lines',
                    line=dict(width=0),
                    showlegend=False,
                    yaxis='y2',
                    visible=is_visible,
                    fill='tonexty',
                    fillcolor='rgba(255, 165, 0, 0.15)',
                    hoverinfo='skip',
                ), secondary_y=True)
                fig.add_trace(go.Scatter(
                    x=cat_data['cat_seq'].tolist(),
                    y=cat_data['max_temp'].tolist(),
                    mode='lines',
                    line=dict(color='rgba(255, 140, 0, 0.6)', width=1, dash='dash', shape='spline'),
                    name=f'{cat_label} 最高气温',
                    showlegend=False,
                    visible=is_visible,
                    hovertemplate="第%{x}次<br>最高气温: %{y:.0f}°C<extra></extra>"
                ), secondary_y=True)
                fig.add_trace(go.Scatter(
                    x=cat_data['cat_seq'].tolist(),
                    y=cat_data['min_temp'].tolist(),
                    mode='lines',
                    line=dict(color='rgba(100, 180, 255, 0.6)', width=1, dash='dash', shape='spline'),
                    name=f'{cat_label} 最低气温',
                    showlegend=False,
                    visible=is_visible,
                    hovertemplate="第%{x}次<br>最低气温: %{y:.0f}°C<extra></extra>"
                ), secondary_y=True)
            else:
                fig.add_trace(go.Scatter(x=[], y=[], visible=False), secondary_y=False)

        total_traces = len(fig.data)
        n_cats = len(cat_order)
        traces_per_cat = 5  # pace ratio + 4 temp traces

        cat_labels_display = [cat_label_map.get(c, c) for c in cat_order]

        def make_visible(cat_idx: int) -> List[bool]:
            visible = [False] * total_traces
            start = cat_idx * traces_per_cat
            for j in range(start, min(start + traces_per_cat, total_traces)):
                visible[j] = True
            return visible

        visibility_matrix = {}
        for cat_idx in range(n_cats):
            visibility_matrix[f"{cat_idx}"] = make_visible(cat_idx)

        fig.update_layout(
            title=None,
            xaxis=dict(title='次数', dtick=1),
            yaxis=dict(title='效率 (m/h)/bpm', side='left'),
            yaxis2=dict(
                title='气温 (°C)',
                side='right',
                overlaying='y',
                showgrid=False,
            ),
            height=400,
            **self._common_layout_style
        )
        
        # 设置X轴刻度：1, 5, 10, 15...（取最大跑类次数）
        max_seq = 0
        for cat in cat_order:
            cat_count = len(temp_df[temp_df['category'] == cat])
            if cat_count > max_seq:
                max_seq = cat_count
        tick_vals = [1] + list(range(5, max_seq + 1, 5))
        tick_texts = [str(t) for t in tick_vals]
        fig.update_xaxes(
            tickmode='array',
            tickvals=tick_vals,
            ticktext=tick_texts,
        )

        result = self._to_js_dict(fig.to_dict())
        result['_temp_hr_filter'] = {
            'cat_labels': cat_labels_display,
            'visibility_matrix': visibility_matrix,
        }
        return result

    # ========================================
    # 新增：气温-功率-心率替代分析（3张图）
    # ========================================

    def create_beats_per_km_chart(self, df: pd.DataFrame) -> Dict:
        """
        beats/km 心率成本趋势图
        - 按跑步类型筛选，默认显示轻松跑
        - 横轴：月份均匀分布，同月内多点抖动散开
        - 点按气温着色（蓝=冷，红=热）
        - 右上角标注平均值
        """
        if df.empty:
            return {}

        df = df.copy().sort_values('date')
        df['date_str'] = df['date'].dt.strftime('%Y-%m-%d')
        df['year_month'] = df['date'].dt.strftime('%y%m')

        # 合并半马/全马为"比赛"
        race_mask = df['category'].isin(['half_marathon', 'full_marathon', 'race_event'])
        df.loc[race_mask, 'category'] = 'race'
        df.loc[race_mask, 'category_name'] = '比赛'

        # 过滤无效数据
        valid = df[(df['avg_hr'] > 0) & (df['avg_pace_sec'] > 0)].copy()
        if len(valid) < 3:
            return {}

        # 计算 beats/km；全部跑类混合后按日期向后滚动 5 次求平均
        valid['beats_km'] = valid['avg_hr'] * (valid['avg_pace_sec'] / 60.0)
        valid = valid.sort_values('date', kind='stable').reset_index(drop=True)
        valid['beats_km_ma5'] = valid['beats_km'].rolling(window=5, min_periods=5).mean()

        # y 轴动态范围：按数据 min/max 加 9% padding，保证极端值完整可见（无硬编码下限）
        vmin = float(valid['beats_km'].min())
        vmax = float(valid['beats_km'].max())
        ypad = max(vmax - vmin, 1.0) * 0.09
        beats_yaxis_range = [vmin - ypad, vmax + ypad]

        # 计算气温（优先 Connect 气象站实测）
        valid['avg_temperature'] = valid.apply(self._eff_temp_c, axis=1)

        # 跑类列表
        cat_list = [c for c in ['easy_run', 'aerobic_run', 'lsd', 'race']
                    if c in valid['category'].values]
        cat_names = {'easy_run': '轻松跑', 'aerobic_run': '有氧耐力', 'lsd': 'LSD', 'race': '比赛'}
        cat_colors = {'easy_run': '#808080', 'aerobic_run': '#87CEEB', 'lsd': '#4169E1', 'race': '#FFD700'}

        valid = valid.copy()
        fig = go.Figure()

        # 气温色带范围（全局统一）
        has_temp = valid['avg_temperature'].notna().any()
        if has_temp:
            cmin = valid['avg_temperature'].min() - 2
            cmax = valid['avg_temperature'].max() + 2
        else:
            cmin, cmax = 0, 30
            has_temp = False

        # 按分类添加 trace
        for cat in cat_list:
            cat_df = valid[valid['category'] == cat].sort_values('date')
            color = cat_colors.get(cat, '#999999')
            name = cat_names.get(cat, cat)
            is_visible = True

            fig.add_trace(go.Scatter(
                x=cat_df['date'].tolist(),
                y=cat_df['beats_km'].tolist(),
                mode='markers',
                name=name,
                marker=dict(
                    size=6,
                    symbol='circle',
                    color=cat_df['avg_temperature'].tolist() if has_temp else color,
                    colorscale='RdBu_r' if has_temp else None,
                    cmin=cmin if has_temp else None,
                    cmax=cmax if has_temp else None,
                    colorbar=dict(title='气温(°C)', thickness=12, len=0.5) if has_temp else None,
                ),
                visible=is_visible,
                hovertemplate=(
                    '<b>%{customdata[0]}</b><br>'
                    '日期: %{customdata[1]}<br>'
                    '心率: %{customdata[2]:.0f} bpm<br>'
                    '配速: %{customdata[3]}/km<br>'
                    '心率成本: %{y:.0f} beats/km'
                    '%{customdata[4]}'
                    '<extra></extra>'
                ),
                customdata=np.stack([
                    cat_df['title'].values,
                    cat_df['date_str'].values,
                    cat_df['avg_hr'].values.astype(float),
                    [self._format_pace(p) for p in cat_df['avg_pace_sec'].values],
                    [f'<br>气温: {t:.0f}°C' if pd.notna(t) else '' for t in cat_df['avg_temperature'].values],
                ], axis=-1),
            ))

        # 全部跑类混合的近 5 次均线；单跑类筛选时隐藏，避免误认为该跑类均线
        fig.add_trace(go.Scatter(
            x=valid['date'].tolist(),
            y=valid['beats_km_ma5'].tolist(),
            mode='lines',
            name='近 5 次均线（全跑类）',
            line=dict(color='#C0392B', width=1),
            connectgaps=False,
            hovertemplate=('日期: %{x|%Y-%m-%d}<br>'
                           '全跑类近 5 次平均心率成本: %{y:.0f} beats/km<extra></extra>'),
        ))

        # 可见性矩阵
        visibility_matrix = {}
        # "全部"：显示所有跑类散点和全跑类均线
        all_vis = [True] * (len(cat_list) + 1)
        visibility_matrix['all'] = all_vis
        for cat in cat_list:
            vis = [False] * (len(cat_list) + 1)
            for i, c2 in enumerate(cat_list):
                if c2 == cat:
                    vis[i] = True
            visibility_matrix[cat] = vis

        # 右上角总体平均值同样混合全部跑类
        avg_beats = valid['beats_km'].mean()
        fig.add_annotation(
            x=1.0, y=1.0, xref='paper', yref='paper',
            text=f'Avg: {avg_beats:.0f} beats/km',
            showarrow=False, font=dict(size=12, color='#666'),
            xanchor='right', yanchor='top',
            bgcolor='rgba(255,255,255,0.8)',
            bordercolor='#ccc', borderwidth=1,
        )

        fig.update_layout(
            title=None,
            xaxis=dict(title='日期', tickangle=0, type='date', tickformat='%m-%d'),
            yaxis=dict(title='心率成本 (beats/km)', range=beats_yaxis_range),
            height=450,
            **self._common_layout_style,
        )

        fig_dict = self._to_js_dict(fig.to_dict())
        fig_dict['_beats_km_filter'] = {
            'cat_labels': ['全部'] + [cat_names.get(c, c) for c in cat_list],
            'cat_keys': ['all'] + cat_list,
            'visibility_matrix': visibility_matrix,
        }
        return fig_dict

    def create_temp_efficiency_cost_chart(self, df: pd.DataFrame) -> Dict:
        """
        气温-效率代价图（散点 + 线性趋势线）
        - X 轴：气温中值 (min+max)/2
        - Y 轴：效率指数 3600000/(配速秒×心率)
        - 散点按跑步类型着色（轻松跑/有氧耐力跑/LSD），近期点更深
        - 趋势线标注：每升高 1°C 效率指数约降多少（折算同心率配速慢多少秒/km）
        - 有效点 <10 时返回空（由模板条件渲染跳过）
        """
        temp_df = self._prepare_temp_data(df)
        if temp_df.empty:
            return {}

        # 只看三类有氧跑（比赛/强度跑会扭曲气温-效率关系）
        aerobic_cats = ['easy_run', 'aerobic_run', 'lsd']
        temp_df = temp_df[temp_df['category'].isin(aerobic_cats)].copy()
        if len(temp_df) < 10:
            return {}

        temp_df = temp_df.sort_values('date').reset_index(drop=True)
        temp_df['date_str'] = temp_df['date'].dt.strftime('%Y-%m-%d')

        # 近期点更深：按时间顺序映射透明度 0.35（最旧）→ 0.95（最新）
        n = len(temp_df)
        if n > 1:
            opacities = [0.35 + 0.60 * i / (n - 1) for i in range(n)]
        else:
            opacities = [0.8]
        temp_df['point_opacity'] = opacities

        cat_label_map = {
            'easy_run': '轻松跑',
            'aerobic_run': '有氧耐力跑',
            'lsd': 'LSD长距离',
        }

        fig = go.Figure()

        for cat in aerobic_cats:
            cat_data = temp_df[temp_df['category'] == cat]
            if cat_data.empty:
                continue
            color = self.CATEGORY_COLORS.get(cat, '#667eea')
            fig.add_trace(go.Scatter(
                x=cat_data['mid_temp'].tolist(),
                y=cat_data['hr_pace_ratio'].tolist(),
                mode='markers',
                name=cat_label_map[cat],
                marker=dict(
                    size=9,
                    color=color,
                    opacity=cat_data['point_opacity'].tolist(),
                    line=dict(color=color, width=1),
                ),
                customdata=list(zip(
                    cat_data['title'].tolist(),
                    cat_data['date_str'].tolist(),
                    cat_data['avg_pace_sec'].tolist(),
                    cat_data['avg_hr'].tolist(),
                    cat_data['distance'].tolist(),
                )),
                hovertemplate=(
                    "<b>%{customdata[0]}</b><br>日期: %{customdata[1]}<br>"
                    "气温: %{x:.1f}°C<br>效率指数: %{y:.0f} (m/h)/bpm<br>"
                    "配速: %{customdata[2]:.0f} 秒/km<br>心率: %{customdata[3]:.0f} bpm<br>"
                    "距离: %{customdata[4]:.2f} km<extra></extra>"
                ),
            ))

        # 线性趋势线（跨全部点）
        x_vals = temp_df['mid_temp'].values
        y_vals = temp_df['hr_pace_ratio'].values
        slope, intercept = np.polyfit(x_vals, y_vals, 1)
        x_range = np.linspace(x_vals.min(), x_vals.max(), 50)
        fig.add_trace(go.Scatter(
            x=x_range.tolist(),
            y=(slope * x_range + intercept).tolist(),
            mode='lines',
            name='趋势线',
            line=dict(color='#333333', width=2, dash='dash'),
            hoverinfo='skip',
        ))

        # 每 °C 代价标注：效率指数斜率 → 同心率配速折算
        # 配速 = 3600000/(效率×心率)，在 median 效率/心率处取导数：dPace = -slope/效率中值 × 配速中值
        eff_med = float(np.median(y_vals))
        hr_med = float(np.median(temp_df['avg_hr'].values))
        pace_med = 3600000.0 / (eff_med * hr_med)
        pace_cost_sec = -slope / eff_med * pace_med  # 每升高 1°C 同心率配速变慢秒数
        cost_text = (
            f"每升高 1°C，效率指数约降 {abs(slope):.1f}"
            f"（约等于同心率配速慢 {pace_cost_sec:.0f} 秒/km）"
        )
        fig.add_annotation(
            x=float(x_range[len(x_range) // 2]),
            y=float(slope * x_range[len(x_range) // 2] + intercept),
            text=cost_text,
            showarrow=True,
            arrowhead=2,
            arrowcolor='#333333',
            ax=0,
            ay=-45,
            font=dict(color='#333333', size=12),
            bgcolor='rgba(255,255,255,0.85)',
        )

        fig.update_layout(
            title=None,
            xaxis=dict(title='气温中值 (°C)'),
            yaxis=dict(title='效率指数 (m/h)/bpm'),
            height=450,
            **self._common_layout_style,
        )

        return self._to_js_dict(fig.to_dict())

    def create_temp_efficiency_chart(self, df: pd.DataFrame) -> Dict:
        """
        气温-心率配速比关系图
        - X 轴：温度（-5°C 到 35°C，每 1°C 一个刻度）
        - Y 轴：该温度下的心率配速比平均值
        - 以轻松跑为主
        """
        temp_df = self._prepare_temp_data(df)
        if temp_df.empty:
            return {}

        # 取气温中值作为该次跑步的代表温度，四舍五入到整数
        temp_df['round_temp'] = temp_df['mid_temp'].round(0).astype(int)

        # 只取轻松跑（数据最充分）
        easy = temp_df[temp_df['category_name'] == '轻松跑']
        if len(easy) < 5:
            return {}

        # 按整数温度分组，计算平均心率配速比
        temp_avg = easy.groupby('round_temp').agg(
            count=('hr_pace_ratio', 'size'),
            avg_hr_pace_ratio=('hr_pace_ratio', 'mean'),
            std_hr_pace_ratio=('hr_pace_ratio', 'std'),
        ).reset_index()

        # 不过滤样本数（1次记录也显示）
        temp_avg = temp_avg.sort_values('round_temp')

        # 创建完整温度范围（-5 到 35）
        full_range = list(range(-5, 36))

        fig = go.Figure()

        # 实际数据点（连线）
        fig.add_trace(go.Scatter(
            x=temp_avg['round_temp'].tolist(),
            y=temp_avg['avg_hr_pace_ratio'].tolist(),
            mode='lines+markers',
            name='效率',
            line=dict(color='#FF6B6B', width=2, shape='spline'),
            marker=dict(size=6, color='#FF6B6B'),
            error_y=dict(
                type='data',
                array=temp_avg['std_hr_pace_ratio'].fillna(0).tolist(),
                visible=True,
                color='rgba(255, 107, 107, 0.3)',
                thickness=1.5,
                width=4,
            ),
            hovertemplate="温度: %{x}°C<br>效率: %{y:.0f} (m/h)/bpm<br>样本: %{customdata}<extra></extra>",
            customdata=temp_avg['count'].tolist(),
        ))

        # 背景温度刻度参考（灰色竖线）
        for t in full_range:
            if t % 5 == 0:  # 每 5 度画一条浅线
                fig.add_vline(x=t, line_color='rgba(150,150,150,0.15)', line_width=1)

        fig.update_layout(
            title=None,
            xaxis=dict(
                title='气温 (°C)',
                range=[-5, 35],
                dtick=1,
                tickvals=list(range(-5, 36)),
                ticktext=[str(t) if t % 5 == 0 else '' for t in range(-5, 36)],
            ),
            yaxis=dict(title='效率 (m/h)/bpm'),
            height=400,
            **self._common_layout_style
        )

        return self._to_js_dict(fig.to_dict())

    def generate_all_charts(self, df: pd.DataFrame) -> Dict[str, Dict]:
        """生成所有图表"""
        charts = {}

        try:
            charts['pace_hr_trend'] = self.create_pace_hr_trend_chart(df)
        except Exception as e:
            logger.warning(f"图表生成失败: pace_hr_trend")
            charts['pace_hr_trend'] = {}

        try:
            charts['monthly_volume'] = self.create_monthly_volume_chart(df)
        except Exception as e:
            logger.warning(f"图表生成失败: monthly_volume")
            charts['monthly_volume'] = {}

        try:
            charts['hr_zone_pie'] = self.create_hr_zone_pie_chart(df)
        except Exception as e:
            logger.warning(f"图表生成失败: hr_zone_pie")
            charts['hr_zone_pie'] = {}

        try:
            charts['category_pie'] = self.create_category_pie_chart(df)
        except Exception as e:
            logger.warning(f"图表生成失败: category_pie")
            charts['category_pie'] = {}

        try:
            charts['hr_zone_stacked'] = self.create_hr_zone_stacked_bar(df)
        except Exception as e:
            logger.warning(f"图表生成失败: hr_zone_stacked")
            charts['hr_zone_stacked'] = {}

        try:
            charts['vr_gct_trend'] = self.create_vr_gct_trend_chart(df)
        except Exception as e:
            logger.warning(f"图表生成失败: vr_gct_trend")
            charts['vr_gct_trend'] = {}

        try:
            charts['training_effect'] = self.create_training_effect_chart(df)
        except Exception as e:
            logger.warning(f"图表生成失败: training_effect")
            charts['training_effect'] = {}

        try:
            charts['temp_hr_scatter'] = self.create_temp_hr_scatter_chart(df)
        except Exception as e:
            logger.warning(f"图表生成失败: temp_hr_scatter")
            charts['temp_hr_scatter'] = {}


        try:
            charts['beats_per_km'] = self.create_beats_per_km_chart(df)
        except Exception as e:
            logger.warning(f"图表生成失败: beats_per_km")
            charts['beats_per_km'] = {}

        try:
            charts['temp_efficiency_cost'] = self.create_temp_efficiency_cost_chart(df)
        except Exception as e:
            logger.warning(f"图表生成失败: temp_efficiency_cost")
            charts['temp_efficiency_cost'] = {}

        return charts

    @staticmethod
    def _smooth_centered_3(values: list) -> list:
        """窗口=3 居中滚动均值；端点窗口截断（取可用邻域），None 位置跳过不填 0。
        用于 P20/P80 阴影带边缘平滑，缓解逐公里锯齿跳动。"""
        n = len(values)
        out = [None] * n
        for i in range(n):
            if values[i] is None:
                continue
            window = [values[j] for j in (i - 1, i, i + 1)
                      if 0 <= j < n and values[j] is not None]
            out[i] = sum(window) / len(window)
        return out

    def _filter_pace_quantile(self, df: pd.DataFrame, min_samples: int = 10) -> pd.DataFrame:
        """按 1%~99% 分位过滤配速异常值；样本 < min_samples 时保守不过滤。"""
        if len(df) < min_samples:
            return df
        pace_min = df['pace_min_km'].quantile(0.01)
        pace_max = df['pace_min_km'].quantile(0.99)
        if pd.isna(pace_min) or pd.isna(pace_max) or pace_min >= pace_max:
            return df
        filtered = df[(df['pace_min_km'] >= pace_min) & (df['pace_min_km'] <= pace_max)].copy()
        # 保守兜底：若全部被过滤则回退原样本
        return filtered if not filtered.empty else df

    @staticmethod
    def _add_band_tail_note(fig, raw_p20: list, total_km: int) -> None:
        """阴影带尾部缺带时在图上直接注明原因（避免看起来像数据/图坏了）。

        2026-12-25：P20-P80 门槛 ≥10 个完整公里样本不降低，仅加视觉说明。
        """
        covered = [i + 1 for i, v in enumerate(raw_p20) if v is not None]
        missing = [k for k in range(1, total_km + 1) if k not in covered]
        if not missing or len(missing) >= total_km:
            # 全部缺失或中间零散缺失：不加尾部专属注释
            return
        # 仅处理尾部连续缺失
        tail_start = min(missing)
        if missing != list(range(tail_start, total_km + 1)):
            return
        txt = (f"{tail_start}km 后完整历史样本<10，未绘区间带" if tail_start < total_km
               else f"{tail_start}km 完整历史样本<10，未绘区间带")
        fig.add_annotation(
            x=total_km, y=1.0, xref='x', yref='paper',
            text=txt, showarrow=False, xanchor='right', yanchor='top',
            font=dict(size=11, color='#888888'),
            bgcolor='rgba(255,255,255,0.85)',
        )

    def _compute_total_km(self, lap_data: list[dict]) -> int:
        """根据分圈数据计算总距离，向下取整为整数KM"""
        total_m = sum(lap.get('distance_m', 0) for lap in lap_data)
        return int(total_m // 1000)

    def generate_lap_pace_chart_v2(self, lap_data: list[dict], history_stats: dict = None,
                                    cat_name: str = '', median_label: str = None) -> str:
        """生成分圈配速对比图表（独立配速图）

        5.0.1 F1：历史基线只消费统一每公里统计（compute_per_km_history_stats 的
        by_km 结果），不再自行遍历 recent_laps 计算中位数/P20-P80。
        5.0.2 F2：median_label 传入时替换中位线名称（如「3 场半马参考中位」）。

        Args:
            lap_data: 本次分圈数据列表
            history_stats: 统一每公里历史统计结果 dict（含 'by_km'），可为 None
            cat_name: 跑步类型名称
            median_label: 历史中位线显示名称（None 用默认「历史中位配速」）

        Returns:
            Plotly 图表的 JSON 字符串
        """
        try:
            if not lap_data:
                return json.dumps({})

            current = sorted(lap_data, key=lambda x: x.get('lap_index', 0))

            # 需求 2：距离取整，只显示到 total_km
            total_km = self._compute_total_km(lap_data)
            if total_km <= 0:
                return json.dumps({})

            # 只取 1~total_km 的分圈数据
            current = [lap for lap in current if 1 <= lap.get('lap_index', 0) <= total_km]
            if not current:
                return json.dumps({})

            x_km = [lap.get('lap_index', i + 1) for i, lap in enumerate(current)]
            pace_values = [lap.get('pace_sec_per_km', 0) for lap in current]
            pace_fmt = [self._format_pace(p) for p in pace_values]

            # 5.0.1 F1：历史中位线/区间直接读取统一统计（残圈过滤、IQR、样本门槛
            # 均在 lap_history_stats 内完成）；P20/P80 数组仅做展示用居中平滑，不回写统计
            by_km = (history_stats or {}).get('by_km', {})
            if (history_stats or {}).get('residual_dropped'):
                logger.info(
                    f"分圈配速图历史基线：剔除残圈 {history_stats['residual_dropped']} 圈"
                    f"（distance_m<{LAP_RESIDUAL_MIN_M}）")
            hist_median_pace, hist_p20_pace, hist_p80_pace = [], [], []
            for lap_idx in range(1, total_km + 1):
                e = by_km.get(lap_idx, {})
                hist_median_pace.append(e.get('median_pace'))
                hist_p20_pace.append(e.get('p20_pace'))
                hist_p80_pace.append(e.get('p80_pace'))
            raw_hist_p20_pace = list(hist_p20_pace)

            # 边缘平滑：P20/P80 数组做窗口=3 居中滚动均值（端点窗口截断，None 跳过不填 0）
            hist_p20_pace = self._smooth_centered_3(hist_p20_pace)
            hist_p80_pace = self._smooth_centered_3(hist_p80_pace)

            hist_x = list(range(1, total_km + 1))

            fig = go.Figure()

            # 填充区域：历史P20 vs P80配速区间（注意：配速越小越快，P20是较快区间，P80是较慢区间）
            # 当前公里样本 >=BAND_MIN_SAMPLES 时绘制；剔除无数据公里，避免阴影掉到 0
            # band trace 最先 add，保证半透明阴影压在主线和中位线下方（z-order 置底）
            if any(v is not None for v in hist_p20_pace):
                band = [(x, a, b) for x, a, b in zip(hist_x, hist_p20_pace, hist_p80_pace)
                        if a is not None and b is not None]
                if band:
                    bx = [p[0] for p in band]
                    fig.add_trace(go.Scatter(
                        x=bx + bx[::-1],
                        y=[p[1] for p in band] + [p[2] for p in reversed(band)],
                        fill='toself',
                        fillcolor='rgba(65, 105, 225, 0.15)',
                        line=dict(color='rgba(255,255,255,0)'),
                        name='历史P20-P80区间',
                        hoverinfo='skip',
                        showlegend=True,
                    ))

            # 历史中位配速（灰色虚线；无有效样本的公里为 None 不绘制）
            _median_name = median_label or '历史中位配速'
            fig.add_trace(go.Scatter(
                x=hist_x,
                y=hist_median_pace,
                mode='lines',
                name=_median_name,
                line=dict(color='#999999', width=2, dash='dash', shape='spline'),
                hovertemplate=f'公里 %{{x}}<br>{_median_name}: %{{customdata}}/KM<extra></extra>',
                customdata=[self._format_pace(v) if v is not None else '--' for v in hist_median_pace],
            ))

            # 本次配速曲线（最后 add，确保压在阴影带上方）
            fig.add_trace(go.Scatter(
                x=x_km,
                y=pace_values,
                mode='lines+markers',
                name='本次配速',
                line=dict(color='#4169E1', width=3, shape='spline'),
                marker=dict(size=8, color='#4169E1'),
                hovertemplate='公里 %{x}<br>配速: %{customdata}/KM<extra></extra>',
                customdata=pace_fmt,
            ))

            # 需求 1：Y 轴使用自定义 ticktext 显示 X:XX/KM 格式
            # 范围取本次与历史区间的并集，避免阴影溢出可视区被裁、刻度缺失
            valid_paces = [p for p in pace_values if p > 0]
            hist_vals = [v for v in (hist_median_pace + hist_p20_pace + hist_p80_pace)
                         if v is not None]
            all_vals = valid_paces + hist_vals
            max_pace = max(all_vals) if all_vals else 420
            min_pace = min(all_vals) if all_vals else 300
            y_padding = (max_pace - min_pace) * 0.15 if max_pace > min_pace else 15
            
            # 生成 Y 轴刻度（以 15 秒为间隔），确保范围覆盖所有刻度
            tick_start = int((min_pace - y_padding) // 15) * 15
            tick_end = int((max_pace + y_padding) // 15 + 1) * 15
            tick_vals = list(range(tick_start, tick_end + 1, 15))
            tick_texts = [self._format_pace(v) for v in tick_vals]
            
            fig.update_layout(
                title=None,
                xaxis=dict(
                    title='公里',
                    range=[0.5, total_km + 0.5],  # 横轴从1开始，避免从0开始显示多余刻度
                    tickmode='linear',
                    tick0=1,
                    dtick=1,
                    ticktext=[f'{k}KM' for k in range(1, total_km + 1)],
                    tickvals=list(range(1, total_km + 1)),
                ),
                yaxis=dict(
                    title='配速',
                    autorange='reversed',  # 配速越小越快，反转 Y 轴
                    tickmode='array',
                    tickvals=tick_vals,
                    ticktext=tick_texts,
                    range=[max_pace + y_padding, max(min_pace - y_padding, 0)],
                ),
                height=450,
                hovermode='x unified',
                **self._common_layout_style,
            )
            
            self._add_band_tail_note(fig, raw_hist_p20_pace, total_km)
            fig_dict = self._to_js_dict(fig.to_dict())
            return json.dumps(fig_dict, ensure_ascii=False)
        except Exception as e:
            logger.warning(f"分圈配速图表生成失败: {e}")
            return json.dumps({})

    def generate_lap_hr_chart(self, lap_data: list[dict], history_stats: dict = None,
                               cat_name: str = '', median_label: str = None) -> str:
        """生成分圈心率对比图表（独立心率图）

        5.0.1 F1：历史基线只消费统一每公里统计（by_km 结果）。
        5.0.2 F2：median_label 传入时替换中位线名称（如「3 场半马参考中位」）。

        Args:
            lap_data: 本次分圈数据列表
            history_stats: 统一每公里历史统计结果 dict（含 'by_km'），可为 None
            cat_name: 跑步类型名称
            median_label: 历史中位线显示名称（None 用默认「历史中位心率」）

        Returns:
            Plotly 图表的 JSON 字符串
        """
        try:
            if not lap_data:
                return json.dumps({})

            current = sorted(lap_data, key=lambda x: x.get('lap_index', 0))

            # 距离取整，与配速图保持一致
            total_km = self._compute_total_km(lap_data)
            if total_km <= 0:
                return json.dumps({})

            # 只取 1~total_km 的分圈数据
            current = [lap for lap in current if 1 <= lap.get('lap_index', 0) <= total_km]
            if not current:
                return json.dumps({})

            x_km = [lap.get('lap_index', i + 1) for i, lap in enumerate(current)]
            hr_values = [lap.get('avg_hr') for lap in current]

            # 5.0.1 F1：历史中位心率/区间直接读取统一统计（与配速图同口径）；
            # P20/P80 数组仅做展示用居中平滑，不回写统计
            by_km = (history_stats or {}).get('by_km', {})
            if (history_stats or {}).get('residual_dropped'):
                logger.info(
                    f"分圈心率图历史基线：剔除残圈 {history_stats['residual_dropped']} 圈"
                    f"（distance_m<{LAP_RESIDUAL_MIN_M}）")
            hist_median_hr, hist_p20_hr, hist_p80_hr = [], [], []
            for lap_idx in range(1, total_km + 1):
                e = by_km.get(lap_idx, {})
                hist_median_hr.append(e.get('median_hr'))
                hist_p20_hr.append(e.get('p20_hr'))
                hist_p80_hr.append(e.get('p80_hr'))
            raw_hist_p20_hr = list(hist_p20_hr)

            # 边缘平滑：P20/P80 数组做窗口=3 居中滚动均值（端点窗口截断，None 跳过不填 0）
            hist_p20_hr = self._smooth_centered_3(hist_p20_hr)
            hist_p80_hr = self._smooth_centered_3(hist_p80_hr)

            hist_x = list(range(1, total_km + 1))

            fig = go.Figure()

            # 填充区域：历史P20 vs P80心率区间
            # 当前公里样本 >=BAND_MIN_SAMPLES 时绘制；剔除无数据公里，避免阴影掉到 0
            # band trace 最先 add，保证半透明阴影压在主线和中位线下方（z-order 置底）
            if any(v is not None for v in hist_p20_hr):
                band = [(x, a, b) for x, a, b in zip(hist_x, hist_p20_hr, hist_p80_hr)
                        if a is not None and b is not None]
                if band:
                    bx = [p[0] for p in band]
                    fig.add_trace(go.Scatter(
                        x=bx + bx[::-1],
                        y=[p[1] for p in band] + [p[2] for p in reversed(band)],
                        fill='toself',
                        fillcolor='rgba(255, 107, 107, 0.15)',
                        line=dict(color='rgba(255,255,255,0)'),
                        name='历史P20-P80区间',
                        hoverinfo='skip',
                        showlegend=True,
                    ))

            # 历史中位心率（灰色虚线；无有效样本的公里为 None 不绘制）
            _median_name_hr = median_label or '历史中位心率'
            fig.add_trace(go.Scatter(
                x=hist_x,
                y=hist_median_hr,
                mode='lines',
                name=_median_name_hr,
                line=dict(color='#999999', width=2, dash='dash', shape='spline'),
                hovertemplate=f'公里 %{{x}}<br>{_median_name_hr}: %{{y:.0f}} bpm<extra></extra>',
            ))

            # 本次心率曲线（最后 add，确保压在阴影带上方）
            fig.add_trace(go.Scatter(
                x=x_km,
                y=hr_values,
                mode='lines+markers',
                name='本次心率',
                line=dict(color='#FF6B6B', width=3, shape='spline'),
                marker=dict(size=8, color='#FF6B6B'),
                hovertemplate='公里 %{x}<br>心率: %{y:.0f} bpm<extra></extra>',
            ))

            # Y 轴范围：只按图上实际绘制的内容计算（本次曲线 + 历史中位线 + P20-P80 带），±5% 边距
            all_hr_values = [h for h in hr_values if h is not None and h > 0]
            for hist_vals in (hist_median_hr, hist_p20_hr, hist_p80_hr):
                all_hr_values.extend(h for h in hist_vals if h is not None and h > 0)
            
            if all_hr_values:
                hr_min = min(all_hr_values)
                hr_max = max(all_hr_values)
                hr_padding = (hr_max - hr_min) * 0.05
                hr_range = [max(hr_min - hr_padding, 60), hr_max + hr_padding]
            else:
                hr_range = [100, 200]
            
            fig.update_layout(
                title=None,
                xaxis=dict(
                    title='公里',
                    range=[0.5, total_km + 0.5],  # 横轴从1开始
                    tickmode='linear',
                    tick0=1,
                    dtick=1,
                    ticktext=[f'{k}KM' for k in range(1, total_km + 1)],
                    tickvals=list(range(1, total_km + 1)),
                ),
                yaxis=dict(
                    title='心率 (bpm)',
                    range=hr_range,
                ),
                height=450,
                hovermode='x unified',
                **self._common_layout_style,
            )
            
            self._add_band_tail_note(fig, raw_hist_p20_hr, total_km)
            fig_dict = self._to_js_dict(fig.to_dict())
            return json.dumps(fig_dict, ensure_ascii=False)
        except Exception as e:
            logger.warning(f"分圈心率图表生成失败: {e}")
            return json.dumps({})

    def create_power_hr_temp_chart(self, df: pd.DataFrame, category: str = 'easy_run') -> Dict:
        """
        功率-气温-心率分组柱状图
        
        Args:
            df: 完整 DataFrame
            category: 跑步分类（如 'easy_run'）
        
        Returns:
            Plotly chart dict（JS 可序列化）
        """
        if df.empty:
            return {}
        
        # 按分类过滤
        category_df = df[df['category'] == category].copy()
        
        # 过滤有效数据（气温优先气象站实测，手表温度兜底）
        category_df = category_df[
            (category_df['avg_power'] > 0) &
            (category_df['avg_hr'].notna())
        ].copy()
        category_df['mid_temp'] = category_df.apply(self._eff_temp_c, axis=1)
        category_df = category_df[category_df['mid_temp'].notna()].copy()
        
        if len(category_df) < 5:  # 至少5个样本
            return {}
        
        # 按5W分箱功率
        category_df['power_bin'] = (category_df['avg_power'] / 5).round() * 5
        
        # 按5°C分箱气温
        temp_bins = [-float('inf'), 15, 20, 25, 30, float('inf')]
        temp_labels = ['<15°C', '15-20°C', '20-25°C', '25-30°C', '30°C+']
        category_df['temp_bin'] = pd.cut(category_df['mid_temp'], bins=temp_bins, labels=temp_labels, include_lowest=True)
        
        # 按(功率区间, 气温区间)分组，计算平均心率和样本数
        grouped = category_df.groupby(['power_bin', 'temp_bin'], observed=False).agg({
            'avg_hr': ['mean', 'count']
        }).round(1)
        
        # 重命名列
        grouped.columns = ['avg_hr', 'count']
        grouped = grouped.reset_index()
        
        # 过滤掉样本数少于2的组合
        grouped = grouped[grouped['count'] >= 2]
        
        if grouped.empty:
            return {}
        
        # 透视表，使功率区间为x轴，气温区间为分组
        pivot_table = grouped.pivot(index='power_bin', columns='temp_bin', values='avg_hr')
        count_table = grouped.pivot(index='power_bin', columns='temp_bin', values='count')
        
        # 按功率区间排序
        pivot_table = pivot_table.sort_index()
        count_table = count_table.reindex(pivot_table.index)
        
        # 生成图表
        fig = go.Figure()
        
        # 定义气温颜色
        temp_colors = {
            '<15°C': '#4A90D9',  # 冷蓝
            '15-20°C': '#5BC0A5',  # 绿蓝
            '20-25°C': '#F5D76E',  # 暖黄
            '25-30°C': '#F7882F',  # 橙色
            '30°C+': '#E74C3C'  # 热红
        }
        
        # 添加每个气温区间的柱状图
        for temp_bin in temp_labels:
            if temp_bin in pivot_table.columns:
                x_values = [f"{int(power)-2.5:.0f}-{int(power)+2.5:.0f}W" for power in pivot_table.index]
                y_values = pivot_table[temp_bin].tolist()
                count_values = count_table[temp_bin].tolist() if temp_bin in count_table.columns else [None] * len(y_values)
                
                # 生成hover文本
                hover_text = []
                for i, (hr, cnt) in enumerate(zip(y_values, count_values)):
                    if pd.notna(hr) and pd.notna(cnt):
                        hover_text.append(f"功率区间: {x_values[i]}<br>平均心率: {hr:.1f} bpm<br>样本数: {int(cnt)}<extra></extra>")
                    else:
                        hover_text.append(f"功率区间: {x_values[i]}<extra></extra>")
                
                fig.add_trace(go.Bar(
                    x=x_values,
                    y=y_values,
                    name=temp_bin,
                    marker_color=temp_colors.get(temp_bin, '#999999'),
                    hovertemplate='%{hovertext}',
                    hovertext=hover_text
                ))
        
        fig.update_layout(
            title=None,
            xaxis=dict(title='功率区间 (W)'),
            yaxis=dict(title='平均心率 (bpm)'),
            barmode='group',
            height=500,
            **self._common_layout_style
        )
        
        return self._to_js_dict(fig.to_dict())
    
    def create_pa_hr_trend_chart(self, pa_hr_history: list) -> Dict:
        """
        Pa:Hr 历史趋势图
        
        Args:
            pa_hr_history: Pa:Hr 历史数据列表，每个元素包含:
                - date: 日期
                - category: 分类
                - category_color: 分类颜色
                - category_icon: 分类图标
                - distance: 距离(km)
                - mid_temp: 中值气温
                - pa_hr_pct: Pa:Hr 百分比
                - pa_hr_abs: Pa:Hr 绝对值
        
        Returns:
            Plotly chart dict（JS 可序列化）
        """
        if not pa_hr_history or len(pa_hr_history) < 3:  # 至少3个样本
            return {}
        
        # 转换为DataFrame便于处理
        import pandas as pd
        df = pd.DataFrame(pa_hr_history)
        
        # 按日期排序
        df['date'] = pd.to_datetime(df['date'])
        df = df.sort_values('date')
        
        fig = go.Figure()
        
        # 添加背景色带（按解读标准）
        # 绿色区域：-3% ~ +3%（稳定区）
        fig.add_hrect(y0=-3, y1=3, line_width=0, fillcolor="green", opacity=0.1)
        # 黄色区域：-5% ~ -3%（正常区）
        fig.add_hrect(y0=-5, y1=-3, line_width=0, fillcolor="yellow", opacity=0.1)
        # 橙色区域：-8% ~ -5%（漂移区）
        fig.add_hrect(y0=-8, y1=-5, line_width=0, fillcolor="orange", opacity=0.1)
        # 红色区域：< -8%（热疲劳区）
        fig.add_hrect(y0=-100, y1=-8, line_width=0, fillcolor="red", opacity=0.1)
        
        # 添加Pa:Hr趋势线
        fig.add_trace(go.Scatter(
            x=df['date'].tolist(),
            y=df['pa_hr_pct'].tolist(),
            mode='lines+markers',
            name='Pa:Hr',
            line=dict(color='blue', width=2),
            marker=dict(size=8, color=df['category_color'].tolist()),
            hovertemplate="日期: %{x}<br>Pa:Hr: %{y:.1f}%<br>类型: %{customdata[0]}<br>距离: %{customdata[1]:.1f}km<br>气温: %{customdata[2]:.1f}°C<extra></extra>",
            customdata=list(zip(df['category'].tolist(), df['distance'].tolist(), df['mid_temp'].tolist()))
        ))
        
        fig.update_layout(
            title=None,
            xaxis=dict(title='日期', tickformat='%Y-%m-%d'),
            yaxis=dict(title='Pa:Hr (%)', range=[-20, 10]),  # 负值表示后半程效率下降
            height=500,
            hovermode='x unified',
            **self._common_layout_style
        )
        
        return self._to_js_dict(fig.to_dict())
