import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { expect, test, vi } from "vitest";
import type { Job, Series } from "../src/api";
import { Jobs } from "../src/pages/Jobs";
import { Search } from "../src/pages/Search";
import { Viewer } from "../src/pages/Viewer";

// env="test" turns off Mantine's transitions and portals, so a dropdown's options are in the page at once.
function renderPage(page: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <MantineProvider env="test">
      <QueryClientProvider client={client}>{page}</QueryClientProvider>
    </MantineProvider>,
  );
}

/** Answers every API call the page makes. */
function stubApi(answer: (url: string, init?: RequestInit) => unknown, status = 200) {
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => Response.json(answer(url, init), { status }));
}

const series = (id: number): Series => ({
  id,
  series_uid: `1.2.${id}`,
  study_uid: "1.2",
  patient_id: "P1",
  study_description: "Chest",
  series_description: `Series ${id}`,
  modality: "CT",
  pixel_spacing: [0.7, 0.7],
  slice_thickness: 1,
  spacing_between_slices: 1,
  slice_spacing: 1,
  num_slices: 10,
  rows: 512,
  columns: 512,
  z_min: 0,
  z_max: 9,
  source_path: `chest/${id}`,
  updated_at: "2026-11-29T10:00:00+00:00",
  analysis_available: false, // keeps the images out: these tests are about the picker
});

const job = (fields: Partial<Job>): Job => ({
  id: 1,
  path: "chest",
  batch_id: null,
  csv_row: null,
  status: "queued",
  error: null,
  series_id: null,
  created_at: "2026-11-29T10:00:00+00:00",
  finished_at: null,
  attempt_count: 1,
  stage: "queued",
  ...fields,
});

test("a failed search shows the reason instead of 'Searching…'", async () => {
  stubApi(() => ({ detail: "Database unavailable" }), 503);
  renderPage(<Search onOpen={() => {}} />);
  await screen.findByText("Database unavailable");
  expect(screen.queryByText("Searching…")).toBeNull();
});

test("a job already done when the page next asks still marks its folder indexed", async () => {
  let indexed = false;
  let jobs: Job[] = [];
  stubApi((url, init) => {
    if (url === "/api/directories") return [{ name: "chest", indexed }];
    if (init?.method === "POST") {
      // A fast worker: the job finishes before the job list is fetched again, so it is never seen running.
      indexed = true;
      jobs = [job({ status: "done", finished_at: "2026-11-29T10:00:01+00:00" })];
      return job({});
    }
    return jobs;
  });
  renderPage(<Jobs onOpen={() => {}} />);
  await screen.findAllByText("chest"); // the folder row, and the path field's suggestion
  // The folder's button comes first; the second "Index" submits the typed path.
  fireEvent.click(screen.getAllByRole("button", { name: "Index" })[0]!);
  await screen.findByRole("button", { name: "Re-index" });
});

test("picking a series hands its numeric id to the app", async () => {
  stubApi((url) => (url.startsWith("/api/series?") ? [series(1), series(2)] : series(1)));
  const onSelect = vi.fn();
  renderPage(<Viewer seriesId={1} onSelect={onSelect} onGoToJobs={() => {}} />);
  fireEvent.click(await screen.findByPlaceholderText("Choose a series"));
  fireEvent.click(await screen.findByRole("option", { name: /Series 2/ }));
  expect(onSelect).toHaveBeenCalledWith(2);
});

test("a saved series that no longer exists is forgotten, so the newest one opens", async () => {
  vi.stubGlobal("fetch", async (url: string) =>
    url.startsWith("/api/series?")
      ? Response.json([series(2)])
      : Response.json({ detail: "Series not found" }, { status: 404 }),
  );
  const onSelect = vi.fn();
  renderPage(<Viewer seriesId={1} onSelect={onSelect} onGoToJobs={() => {}} />);
  await waitFor(() => expect(onSelect).toHaveBeenCalledWith(null));
});
