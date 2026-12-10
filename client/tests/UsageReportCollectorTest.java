package org.botheart.companion;

import java.time.LocalDate;
import java.util.ArrayList;
import java.util.List;
import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;
import org.junit.Test;

public final class UsageReportCollectorTest {
    private static final LocalDate MONDAY = LocalDate.of(2026, 4, 6);
    private static final String APP_PACKAGE = "org.botheart.privateapp";
    private static final String APP_LABEL = "Private App";
    private static final String CATEGORY = "Private Category";

    public static void main(String[] args) throws JSONException {
        var tests = new UsageReportCollectorTest();
        tests.fractionalAndLegacyDaysCombineWithPreviousWeek();
        tests.missingDayStaysIncompleteAndHasNoComparison();
        tests.customRangeCombinesDailySnapshotsAndKeepsCoverage();
        tests.customRangeRejectsInvalidDates();
        tests.customSendsOnlySummaryAndOptionalTaskId();
        System.out.println("Usage report collector JSON assertions passed");
    }

    @Test
    public void fractionalAndLegacyDaysCombineWithPreviousWeek() throws JSONException {
        var current = new ArrayList<JSONObject>();
        current.add(day(MONDAY.plusDays(1), 40_000L, true));
        current.add(day(MONDAY, 35_000L, true));
        for (int day = 2; day < 7; day++) current.add(day(MONDAY.plusDays(day), 120_000L, false));
        var previous = new ArrayList<JSONObject>();
        for (int day = 0; day < 7; day++) previous.add(day(MONDAY.minusWeeks(1).plusDays(day), 60_000L, false));

        JSONObject report = UsageReportCollector.aggregateWeek(MONDAY, current, previous);
        check(report.getBoolean("complete"), "seven observed days cover the week");
        check(report.getInt("total_minutes") == 11, "seconds from both days accumulate before flooring");
        check(report.getLong("total_millis") == 675_000, "millisecond precision survives mixed snapshots");
        check(report.getInt("bedtime_minutes") == 11, "bedtime aggregates across days");
        check(report.getJSONArray("hours").length() == 24 && report.getJSONArray("hours").getInt(0) == 11,
                "hour zero combines across days and the array has 24 buckets");
        JSONObject app = report.getJSONArray("apps").getJSONObject(0);
        check(app.getString("package").equals(APP_PACKAGE) && app.getString("label").equals(APP_LABEL), "local app detail");
        check(app.getInt("minutes") == 11 && app.getString("category").equals(CATEGORY), "weekly app duration and category");
        JSONObject category = report.getJSONArray("categories").getJSONObject(0);
        check(category.getString("label").equals(CATEGORY) && category.getInt("minutes") == 11, "weekly category duration");
        check(report.getJSONArray("days").getJSONObject(0).getString("date").equals(MONDAY.toString()), "date sorts days");
        check(report.getInt("previous_week_minutes") == 7 && report.getInt("week_delta_minutes") == 4,
                "comparison uses the prior seven days");
        String externalText = report.getString("summary") + report.getJSONArray("recommendations");
        check(!externalText.contains(APP_PACKAGE) && !externalText.contains(APP_LABEL) && !externalText.contains(CATEGORY),
                "external text has no app metadata");
    }

    @Test
    public void missingDayStaysIncompleteAndHasNoComparison() throws JSONException {
        JSONObject report = UsageReportCollector.aggregateWeek(MONDAY,
                List.of(day(MONDAY.plusDays(1), 120_000L, true)), List.of());
        check(!report.getBoolean("complete") && report.getInt("total_minutes") == 2, "partial week preserves observed usage");
        JSONArray days = report.getJSONArray("days");
        check(days.length() == 7 && !days.getJSONObject(0).getBoolean("complete"), "missing day has explicit incomplete coverage");
        check(days.getJSONObject(1).getBoolean("complete"), "provided day's coverage retained");
        check(report.has("previous_week_minutes") && report.isNull("previous_week_minutes"), "missing prior week is unknown");
        check(report.has("week_delta_minutes") && report.isNull("week_delta_minutes"), "partial coverage suppresses comparison");
    }

    @Test
    public void customRangeCombinesDailySnapshotsAndKeepsCoverage() throws JSONException {
        var end = MONDAY.plusDays(3);
        var report = UsageReportCollector.aggregateCustom(MONDAY, end, end, List.of(
                day(MONDAY, 35_000, true), day(MONDAY.plusDays(1), 40_000, true)));
        var days = report.getJSONArray("days");
        check(report.getLong("total_millis") == 75_000, "custom range sums exact daily snapshots");
        check(days.length() == 4 && !days.getJSONObject(2).getBoolean("observed"), "missing date is explicit");
        check(days.getJSONObject(3).getBoolean("today") && !days.getJSONObject(3).getBoolean("complete"),
                "the inclusive end is marked as partial today");
        check(report.getString("summary").contains(end.toString()), "QQ summary identifies both dates");
        check(!report.getString("summary").contains(APP_LABEL), "custom summary keeps app names local");
    }

    @Test
    public void customRangeRejectsInvalidDates() {
        var today = MONDAY.plusDays(55);
        check(UsageReport.validCustomRange(MONDAY, today, today), "56 inclusive dates are valid");
        check(!UsageReport.validCustomRange(MONDAY.minusDays(1), today, today), "57 dates are rejected");
        check(!UsageReport.validCustomRange(MONDAY, today.plusDays(1), today), "future dates are rejected");
        check(!UsageReport.validCustomRange(today, MONDAY, today), "reversed dates are rejected");
    }

    @Test
    public void customSendsOnlySummaryAndOptionalTaskId() throws JSONException {
        var report = UsageReportCollector.aggregateCustom(MONDAY, MONDAY, MONDAY.plusDays(1),
                List.of(day(MONDAY, 90_000, true)));
        var manual = UsageReportRequests.payload(report, null);
        check(manual.length() == 4 && manual.getString("kind").equals("custom")
                && manual.getString("start").equals(MONDAY.toString()) && manual.getString("end").equals(MONDAY.toString())
                && manual.has("summary"), "manual payload is summary-only");
        var requested = UsageReportRequests.payload(report, "qq-task");
        check(requested.length() == 5 && requested.getString("request_id").equals("qq-task"), "QQ task has matching ID");
        var text = requested.getString("summary");
        check(!text.contains(APP_PACKAGE) && !text.contains(APP_LABEL) && !text.contains(CATEGORY), "app metadata stays on phone");
        check(text.contains("\n1. "), "summary includes advice");
    }

    @Test
    public void historicalCustomSummaryFiltersAppsAndMarksLegacyTotals() throws JSONException {
        var snapshot = day(MONDAY, 90_000, true);
        snapshot.getJSONArray("apps").put(new JSONObject().put("package", "com.miui.home")
                .put("label", "桌面").put("category", "系统与工具").put("millis", 60_000));
        snapshot.put("total_millis", 150_000);
        var report = UsageReportCollector.aggregateCustom(MONDAY, MONDAY, MONDAY.plusDays(1), List.of(snapshot));
        check(report.getJSONArray("apps").length() == 1, "desktop stays out of the app breakdown");
        check(report.getJSONArray("categories").length() == 1, "desktop stays out of category totals");
        check(report.getLong("total_millis") == 150_000, "archived time series retains its original total");
        String summary = UsageReportRequests.payload(report, null).getString("summary");
        check(summary.contains("历史汇总包含当时记录的系统界面用量"), "outgoing summary qualifies its legacy totals");
    }

    private static JSONObject day(LocalDate date, long millis, boolean precise) throws JSONException {
        JSONArray hours = new JSONArray();
        JSONArray exactHours = new JSONArray();
        int minutes = (int) (millis / 60_000L);
        for (int hour = 0; hour < 24; hour++) {
            hours.put(hour == 0 ? minutes : 0);
            exactHours.put(hour == 0 ? millis : 0);
        }
        JSONObject app = new JSONObject().put("package", APP_PACKAGE).put("label", APP_LABEL)
                .put("category", CATEGORY).put("minutes", minutes);
        JSONObject snapshot = new JSONObject().put("complete", true).put("total_minutes", minutes)
                .put("bedtime_minutes", minutes).put("hours", hours).put("apps", new JSONArray().put(app))
                .put("categories", new JSONArray().put(new JSONObject().put("label", CATEGORY).put("minutes", minutes)))
                .put("days", new JSONArray().put(new JSONObject().put("date", date.toString()).put("minutes", minutes)));
        if (precise) {
            app.put("millis", millis);
            snapshot.put("total_millis", millis).put("bedtime_millis", millis).put("hours_millis", exactHours);
        }
        return snapshot;
    }

    private static void check(boolean condition, String behavior) {
        if (!condition) throw new AssertionError(behavior);
    }
}
