// Command bybit-funding reads a single public Bybit V5 funding history snapshot.
package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/http"
	"os"
	"regexp"
	"sort"
	"strconv"
	"time"

	bybit "github.com/hirokisan/bybit/v2"
)

const maxRates = 8

var (
	symbolPattern   = regexp.MustCompile("^[A-Z0-9]{1,24}USDT$")
	invalidSnapshot = errors.New("invalid Bybit funding snapshot")
)

type observation struct {
	Timestamp int64   `json:"ts"`
	Rate      float64 `json:"rate"`
}

type history struct {
	Symbol string        `json:"symbol"`
	Rates  []observation `json:"rates"`
}

func publicClient() *http.Client {
	return &http.Client{
		Timeout: 6 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
}

func fetch(args []string, client *http.Client) (history, error) {
	if len(args) != 2 || !symbolPattern.MatchString(args[0]) {
		return history{}, errors.New("usage: bybit-funding SYMBOLUSDT END_MS")
	}
	end, err := strconv.ParseInt(args[1], 10, 64)
	if err != nil || end <= 0 {
		return history{}, errors.New("expected a positive Unix timestamp in milliseconds")
	}
	limit := maxRates
	symbol := bybit.SymbolV5(args[0])
	sdk := bybit.NewClient().WithHTTPClient(client)
	response, err := sdk.V5().Market().GetFundingRateHistory(bybit.V5GetFundingRateHistoryParam{
		Category: bybit.CategoryV5Linear,
		Symbol:   symbol,
		EndTime:  &end,
		Limit:    &limit,
	})
	if err != nil {
		return history{}, errors.New("Bybit funding history unavailable")
	}
	rows := response.Result.List
	if response.Result.Category != bybit.CategoryV5Linear || len(rows) == 0 || len(rows) > maxRates {
		return history{}, invalidSnapshot
	}
	data := history{Symbol: args[0], Rates: make([]observation, 0, len(rows))}
	seen := make(map[int64]bool)
	for _, row := range rows {
		ts, err := strconv.ParseInt(row.FundingRateTimestamp, 10, 64)
		if err != nil || ts <= 0 || ts > end || seen[ts] || row.Symbol != symbol {
			return history{}, invalidSnapshot
		}
		seen[ts] = true
		rate, err := strconv.ParseFloat(row.FundingRate, 64)
		if err != nil || math.IsNaN(rate) || math.IsInf(rate, 0) {
			return history{}, invalidSnapshot
		}
		data.Rates = append(data.Rates, observation{Timestamp: ts, Rate: rate})
	}
	sort.Slice(data.Rates, func(i, j int) bool { return data.Rates[i].Timestamp < data.Rates[j].Timestamp })
	return data, nil
}

func main() {
	data, err := fetch(os.Args[1:], publicClient())
	if err == nil {
		err = json.NewEncoder(os.Stdout).Encode(data)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
