"use client";

import { FormEvent, useCallback, useEffect, useRef, useState } from "react";

interface SectionItem {
  quarter: string;
  enroll_code: string;
  course_id: string;
  dept: string;
  course_number: string;
  level: "lower" | "upper" | "grad";
  title: string;
  section_code: string;
  instruction_type: string | null;
  days: string;
  times: string;
  instructor: string;
  max_enroll: number | null;
  enrolled_total: number | null;
  open_seats: number;
  class_closed: boolean;
  course_cancelled: boolean;
}

interface SectionsResponse {
  total: number;
  limit: number;
  offset: number;
  sections: SectionItem[];
}

interface CreateWatchResponse {
  watch_id: number;
  email: string;
  email_verified: boolean;
  quarter: string;
  enroll_code: string;
  course_id: string;
  message: string;
}

interface FilterState {
  quarter: string;
  q: string;
  dept: string;
  level: string;
  startAfter: string;
  endBefore: string;
  instructor: string;
  excludeDays: string[];
  onlyOpen: boolean;
}

const API_BASE_URL = (
  process.env.NEXT_PUBLIC_API_URL ?? "http://127.0.0.1:8000"
).replace(/\/$/, "");

const DEFAULT_FILTERS: FilterState = {
  quarter: "20271",
  q: "",
  dept: "",
  level: "",
  startAfter: "",
  endBefore: "",
  instructor: "",
  excludeDays: [],
  onlyOpen: false,
};

const DAY_OPTIONS = [
  { code: "M", label: "Mon (M)" },
  { code: "T", label: "Tue (T)" },
  { code: "W", label: "Wed (W)" },
  { code: "R", label: "Thu (R)" },
  { code: "F", label: "Fri (F)" },
] as const;

const LEVEL_OPTIONS = [
  { value: "", label: "All levels" },
  { value: "lower", label: "Lower-div (1–99)" },
  { value: "upper", label: "Upper-div (100–199)" },
  { value: "grad", label: "Grad (200+)" },
] as const;

const PAGE_SIZE = 50;

function formatQuarterLabel(quarter: string): string {
  const year = quarter.slice(0, 4);
  const termMap: Record<string, string> = {
    "1": "Winter",
    "2": "Spring",
    "3": "Summer",
    "4": "Fall",
  };
  const term = termMap[quarter.slice(4, 5)] ?? "Quarter";
  return `${term} ${year} (${quarter})`;
}

function renderStatusBadge(section: SectionItem) {
  if (section.course_cancelled) {
    return <span className="badge badge-closed">Cancelled</span>;
  }
  if (section.class_closed) {
    return <span className="badge badge-closed">Closed</span>;
  }
  if (section.max_enroll === null) {
    return <span className="badge badge-closed">Cap N/A</span>;
  }
  if (section.open_seats > 0) {
    return (
      <span className="badge badge-open">
        Open: {section.open_seats} / {section.max_enroll}
      </span>
    );
  }
  return <span className="badge badge-full">Full (0 / {section.max_enroll})</span>;
}

export default function SearchPage() {
  const [quarters, setQuarters] = useState<string[]>(["20271"]);
  const [departments, setDepartments] = useState<string[]>([]);

  const [filters, setFilters] = useState<FilterState>(DEFAULT_FILTERS);
  const [offset, setOffset] = useState(0);
  const [result, setResult] = useState<SectionsResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const dialogRef = useRef<HTMLDialogElement>(null);
  const emailInputRef = useRef<HTMLInputElement>(null);
  const [selectedSection, setSelectedSection] = useState<SectionItem | null>(null);
  const [alertEmail, setAlertEmail] = useState("");
  const [alertSubmitting, setAlertSubmitting] = useState(false);
  const [alertError, setAlertError] = useState<string | null>(null);
  const [alertSuccess, setAlertSuccess] = useState<string | null>(null);

  const fetchSections = useCallback(
    async (active: FilterState, targetOffset: number) => {
      const params = new URLSearchParams({
        quarter: active.quarter,
        limit: String(PAGE_SIZE),
        offset: String(targetOffset),
      });
      if (active.q.trim()) params.set("q", active.q.trim());
      if (active.dept.trim()) params.set("dept", active.dept.trim());
      if (active.level) params.set("level", active.level);
      if (active.startAfter) params.set("start_after", active.startAfter);
      if (active.endBefore) params.set("end_before", active.endBefore);
      if (active.instructor.trim()) params.set("instructor", active.instructor.trim());
      if (active.onlyOpen) params.set("only_open", "true");
      for (const day of active.excludeDays) {
        params.append("exclude_days", day);
      }

      setLoading(true);
      setError(null);
      try {
        const res = await fetch(`${API_BASE_URL}/sections?${params.toString()}`);
        if (!res.ok) {
          throw new Error(`Search request failed (${res.status})`);
        }
        const data: SectionsResponse = await res.json();
        setResult(data);
        setOffset(targetOffset);
      } catch (err) {
        setError(
          err instanceof Error
            ? err.message
            : "Could not reach the SeatWatch API."
        );
      } finally {
        setLoading(false);
      }
    },
    []
  );

  useEffect(() => {
    let active = true;
    async function loadMeta() {
      try {
        const [qRes, dRes] = await Promise.all([
          fetch(`${API_BASE_URL}/quarters`),
          fetch(`${API_BASE_URL}/departments?quarter=${encodeURIComponent(filters.quarter)}`),
        ]);
        if (!active) return;
        if (qRes.ok) {
          const qData: { quarters: string[] } = await qRes.json();
          if (qData.quarters.length > 0) {
            setQuarters(qData.quarters);
          }
        }
        if (dRes.ok) {
          const dData: { departments: string[] } = await dRes.json();
          setDepartments(dData.departments);
        }
      } catch {
        // Metadata load failures surface in the main search error banner if API is down.
      }
    }
    loadMeta();
    return () => {
      active = false;
    };
  }, [filters.quarter]);

  useEffect(() => {
    fetchSections(DEFAULT_FILTERS, 0);
  }, [fetchSections]);

  function toggleExcludedDay(day: string) {
    setFilters((prev) => ({
      ...prev,
      excludeDays: prev.excludeDays.includes(day)
        ? prev.excludeDays.filter((item) => item !== day)
        : [...prev.excludeDays, day],
    }));
  }

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    fetchSections(filters, 0);
  }

  function handleReset() {
    const reset: FilterState = { ...DEFAULT_FILTERS, quarter: filters.quarter };
    setFilters(reset);
    fetchSections(reset, 0);
  }

  function openAlertDialog(section: SectionItem) {
    setSelectedSection(section);
    setAlertError(null);
    setAlertSuccess(null);
    dialogRef.current?.showModal();
    requestAnimationFrame(() => emailInputRef.current?.focus());
  }

  function handleDialogClose() {
    setAlertError(null);
    setAlertSuccess(null);
    setAlertSubmitting(false);
  }

  async function handleAlertSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!selectedSection) return;

    setAlertSubmitting(true);
    setAlertError(null);
    setAlertSuccess(null);

    try {
      const res = await fetch(`${API_BASE_URL}/watches`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          email: alertEmail,
          quarter: selectedSection.quarter,
          enroll_code: selectedSection.enroll_code,
        }),
      });
      const payload = await res.json();
      if (!res.ok) {
        const detail = typeof payload?.detail === "string"
          ? payload.detail
          : "Could not save seat alert.";
        throw new Error(detail);
      }
      const created = payload as CreateWatchResponse;
      setAlertSuccess(created.message);
    } catch (err) {
      setAlertError(
        err instanceof Error ? err.message : "Could not save seat alert."
      );
    } finally {
      setAlertSubmitting(false);
    }
  }

  const total = result?.total ?? 0;
  const shownStart = total === 0 ? 0 : offset + 1;
  const shownEnd = Math.min(offset + (result?.sections.length ?? 0), total);

  return (
    <>
      <a href="#main-content" className="skip-link visually-hidden">
        Skip to main content
      </a>

      <header className="site-header">
        <div className="container header-inner">
          <span className="brand">SeatWatch</span>
          <p className="brand-subtitle">
            UCSB cached course search &amp; live seat alerts
          </p>
        </div>
      </header>

      <main className="container main-content">
        <h1 id="main-content" tabIndex={-1} className="page-title">
          Search UCSB Sections
        </h1>
        <p className="page-intro">
          Filter cached UCSB sections by department, course level, meeting times, and open seats.
        </p>

        <search className="filter-card">
          <form onSubmit={handleSubmit} aria-labelledby="main-content">
            <div className="filter-grid">
              <div className="field">
                <label htmlFor="quarter">Quarter</label>
                <select
                  id="quarter"
                  name="quarter"
                  value={filters.quarter}
                  onChange={(e) =>
                    setFilters((prev) => ({ ...prev, quarter: e.target.value }))
                  }
                >
                  {quarters.map((item) => (
                    <option key={item} value={item}>
                      {formatQuarterLabel(item)}
                    </option>
                  ))}
                </select>
              </div>

              <div className="field">
                <label htmlFor="dept">Department</label>
                <input
                  id="dept"
                  name="dept"
                  type="text"
                  list="department-options"
                  value={filters.dept}
                  onChange={(e) =>
                    setFilters((prev) => ({ ...prev, dept: e.target.value }))
                  }
                  placeholder="e.g. MATH, CMPSC"
                  autoCorrect="off"
                  autoCapitalize="none"
                  spellCheck={false}
                />
                <datalist id="department-options">
                  {departments.map((code) => (
                    <option key={code} value={code} />
                  ))}
                </datalist>
              </div>

              <div className="field">
                <label htmlFor="q">Course, title, or enroll code</label>
                <input
                  id="q"
                  name="q"
                  type="search"
                  value={filters.q}
                  onChange={(e) =>
                    setFilters((prev) => ({ ...prev, q: e.target.value }))
                  }
                  placeholder="e.g. 108A, linear algebra"
                  autoCorrect="off"
                  autoCapitalize="none"
                  spellCheck={false}
                />
              </div>

              <div className="field">
                <label htmlFor="instructor">Instructor</label>
                <input
                  id="instructor"
                  name="instructor"
                  type="text"
                  value={filters.instructor}
                  onChange={(e) =>
                    setFilters((prev) => ({ ...prev, instructor: e.target.value }))
                  }
                  placeholder="e.g. PORTER"
                  autoCorrect="off"
                  autoCapitalize="none"
                  spellCheck={false}
                />
              </div>

              <div className="field">
                <label htmlFor="start-after">Starts at or after</label>
                <input
                  id="start-after"
                  name="start_after"
                  type="time"
                  value={filters.startAfter}
                  onChange={(e) =>
                    setFilters((prev) => ({ ...prev, startAfter: e.target.value }))
                  }
                />
              </div>

              <div className="field">
                <label htmlFor="end-before">Ends at or before</label>
                <input
                  id="end-before"
                  name="end_before"
                  type="time"
                  value={filters.endBefore}
                  onChange={(e) =>
                    setFilters((prev) => ({ ...prev, endBefore: e.target.value }))
                  }
                />
              </div>
            </div>

            <div className="fieldset-row">
              <fieldset className="control-fieldset">
                <legend>Course level</legend>
                <div className="choice-list">
                  {LEVEL_OPTIONS.map((opt) => (
                    <label key={opt.value || "all"} className="choice-item">
                      <input
                        type="radio"
                        name="level"
                        value={opt.value}
                        checked={filters.level === opt.value}
                        onChange={(e) =>
                          setFilters((prev) => ({ ...prev, level: e.target.value }))
                        }
                      />
                      <span>{opt.label}</span>
                    </label>
                  ))}
                </div>
              </fieldset>

              <fieldset className="control-fieldset">
                <legend>Exclude meeting days</legend>
                <div className="choice-list">
                  {DAY_OPTIONS.map((day) => (
                    <label key={day.code} className="choice-item">
                      <input
                        type="checkbox"
                        name="exclude_days"
                        value={day.code}
                        checked={filters.excludeDays.includes(day.code)}
                        onChange={() => toggleExcludedDay(day.code)}
                      />
                      <span>{day.label}</span>
                    </label>
                  ))}
                </div>
              </fieldset>

              <fieldset className="control-fieldset">
                <legend>Availability</legend>
                <div className="choice-list">
                  <label className="choice-item">
                    <input
                      type="checkbox"
                      name="only_open"
                      checked={filters.onlyOpen}
                      onChange={(e) =>
                        setFilters((prev) => ({ ...prev, onlyOpen: e.target.checked }))
                      }
                    />
                    <span>Open seats only</span>
                  </label>
                </div>
              </fieldset>
            </div>

            <div className="actions-row">
              <button type="submit" className="btn-primary" disabled={loading}>
                {loading ? "Searching..." : "Search sections"}
              </button>
              <button type="button" className="btn-secondary" onClick={handleReset}>
                Clear filters
              </button>
            </div>
          </form>
        </search>

        {error && (
          <div role="alert" className="alert-error">
            {error} — make sure FastAPI is running at <span className="mono">{API_BASE_URL}</span>.
          </div>
        )}

        <div className="status-bar">
          <p className="status-text" aria-live="polite">
            {loading
              ? "Loading sections..."
              : `Showing ${shownStart}–${shownEnd} of ${total} matching sections`}
          </p>
        </div>

        <div
          tabIndex={0}
          role="region"
          aria-labelledby="results-caption"
          className="table-wrapper"
        >
          <table>
            <caption id="results-caption">Matching UCSB Sections</caption>
            <thead>
              <tr>
                <th scope="col">Course</th>
                <th scope="col">Section</th>
                <th scope="col">Enroll Code</th>
                <th scope="col">Days &amp; Time</th>
                <th scope="col">Instructor</th>
                <th scope="col">Seats</th>
                <th scope="col">Alert</th>
              </tr>
            </thead>
            <tbody>
              {!loading && result?.sections.length === 0 ? (
                <tr>
                  <td colSpan={7}>
                    No cached sections matched those filters. Try widening your time or day filters.
                  </td>
                </tr>
              ) : (
                result?.sections.map((section) => {
                  const isFullWatchable =
                    !section.course_cancelled &&
                    !section.class_closed &&
                    section.max_enroll !== null &&
                    section.open_seats === 0;

                  return (
                    <tr key={`${section.quarter}-${section.enroll_code}`}>
                      <th scope="row">
                        {section.course_id}
                        <span className="course-sub">{section.title}</span>
                      </th>
                      <td data-label="Section">
                        {section.section_code}
                        {section.instruction_type ? ` (${section.instruction_type})` : ""}
                      </td>
                      <td data-label="Enroll Code" className="mono">
                        {section.enroll_code}
                      </td>
                      <td data-label="Days & Time">{section.times}</td>
                      <td data-label="Instructor">{section.instructor}</td>
                      <td data-label="Seats">{renderStatusBadge(section)}</td>
                      <td data-label="Alert">
                        {isFullWatchable ? (
                          <button
                            type="button"
                            className="btn-alert"
                            onClick={() => openAlertDialog(section)}
                            aria-label={`Alert me for ${section.course_id} section ${section.section_code}`}
                          >
                            Alert me
                          </button>
                        ) : section.open_seats > 0 ? (
                          <a
                            href="https://my.sa.ucsb.edu/gold/"
                            target="_blank"
                            rel="noreferrer"
                            className="gold-link"
                          >
                            Register on GOLD
                          </a>
                        ) : (
                          "—"
                        )}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>

        {total > PAGE_SIZE && (
          <div className="pagination-row">
            <button
              type="button"
              className="btn-secondary"
              disabled={loading || offset === 0}
              onClick={() => fetchSections(filters, Math.max(0, offset - PAGE_SIZE))}
            >
              Previous page
            </button>
            <span className="status-text">
              Page {Math.floor(offset / PAGE_SIZE) + 1} of {Math.ceil(total / PAGE_SIZE)}
            </span>
            <button
              type="button"
              className="btn-secondary"
              disabled={loading || offset + PAGE_SIZE >= total}
              onClick={() => fetchSections(filters, offset + PAGE_SIZE)}
            >
              Next page
            </button>
          </div>
        )}
      </main>

      <dialog
        ref={dialogRef}
        aria-labelledby="alert-dialog-title"
        className="alert-dialog"
        onClose={handleDialogClose}
      >
        <h1 id="alert-dialog-title" className="dialog-title">
          Set Seat Alert
        </h1>
        {selectedSection && (
          <p className="dialog-meta">
            <strong>{selectedSection.course_id}</strong> &middot; Section{" "}
            {selectedSection.section_code} (<span className="mono">{selectedSection.enroll_code}</span>)
            <br />
            {selectedSection.times} &middot; {selectedSection.instructor}
          </p>
        )}

        <form onSubmit={handleAlertSubmit}>
          <div className="field">
            <label htmlFor="alert-email">Email address</label>
            <span id="alert-email-hint" className="hint">
              We&apos;ll send a one-click confirmation link. Only your email is stored.
            </span>
            <input
              ref={emailInputRef}
              id="alert-email"
              name="email"
              type="email"
              autoComplete="email"
              autoCorrect="off"
              autoCapitalize="none"
              spellCheck={false}
              aria-describedby="alert-email-hint"
              value={alertEmail}
              onChange={(e) => setAlertEmail(e.target.value)}
              placeholder="you@ucsb.edu"
              required
            />
          </div>

          {alertError && (
            <div role="alert" className="alert-error" style={{ marginTop: "0.75rem", marginBottom: 0 }}>
              {alertError}
            </div>
          )}

          {alertSuccess && (
            <div role="status" className="alert-success" style={{ marginTop: "0.75rem" }}>
              {alertSuccess}
            </div>
          )}

          <div className="actions-row" style={{ marginTop: "1rem" }}>
            <button type="submit" className="btn-primary" disabled={alertSubmitting}>
              {alertSubmitting ? "Saving..." : "Notify me"}
            </button>
            <button
              type="button"
              className="btn-secondary"
              onClick={() => dialogRef.current?.close()}
            >
              Close
            </button>
          </div>
        </form>
      </dialog>

      <footer className="site-footer">
        <div className="container">
          Unofficial UCSB student tool — not affiliated with UCSB or GOLD. Register directly on{" "}
          <a href="https://my.sa.ucsb.edu/gold/" target="_blank" rel="noreferrer">
            UCSB GOLD
          </a>
          .
        </div>
      </footer>
    </>
  );
}
